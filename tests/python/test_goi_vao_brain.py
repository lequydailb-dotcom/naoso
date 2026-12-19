"""Agent, workflow và skill do gói mang tới: được ghi vào brain, nhưng công người dùng thì KHÔNG BAO GIỜ mất.

    python tests/run.py goi_vao_brain

Chạy không cần pytest, không ra mạng, không dùng brain thật.

Tại sao tách riêng khỏi phần connector và plugin: hai thứ đó nằm gọn TRONG thư mục gói, gỡ gói là
xoá thư mục ấy và chẳng ai thiệt gì. Còn agent, workflow, skill thì nằm trong BRAIN, chỗ người dùng
ngồi SỬA hằng ngày.

Vì thế cả file chỉ hỏi một điều: **Naota có lúc nào xoá hay ghi đè chữ người dùng tự viết không.**
Sai ở đây là lỗi nặng nhất một trình cài làm ra được: gói cài lại mất ba giây, chữ người ta viết thì
không lấy lại được.

Ba luật được canh:

1. Cài thì KHÔNG ghi đè mục đã có sẵn mà không phải do gói đặt vào.
2. Cập nhật chỉ ghi đè mục còn Y NGUYÊN như lúc gói đặt.
3. Gỡ chỉ xoá mục còn y nguyên; mục đã sửa thì GIỮ và báo ra.

Đi kèm hai phần nhỏ của cùng đợt: token cho kho riêng (mã hoá khi lưu, gửi bằng header, BỎ khi bị
chuyển hướng sang host khác) và nhãn nguồn chính chủ / cộng đồng.
"""

from _paths import ROOT, SERVER, DASHBOARD  # noqa: E402,F401
import json
import re
import shutil
import sys
import tempfile
from pathlib import Path

import pack_vault as pv

failed = []


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed.append(label)


def text_of(path):
    return path.read_text(encoding='utf-8')


def make_pack(root: Path, agent='tro-ly', skill='viet-email', body='Nội dung gốc'):
    """A pack folder carrying one agent, one workflow and one skill."""
    for sub in ('agents', 'workflows', Path('skills') / skill):
        (root / sub).mkdir(parents=True, exist_ok=True)
    files = {
        root / 'agents' / f'{agent}.md': f'---\ntype: agent\nname: Trợ lý\n---\n{body}\n',
        root / 'workflows' / 'quy-trinh.md': f'---\nname: Quy trình\nstatus: active\n---\n{body}\n',
        root
        / 'skills'
        / skill
        / 'SKILL.md': '---\nname: Viết email\ndescription: Soạn thư\n---\nHướng dẫn\n',
    }
    for path, content in files.items():
        path.write_text(content, encoding='utf-8')
    return root


def fresh_brain(base: Path, name):
    path = base / name
    path.mkdir()
    return path


def install_update_remove(base, pack):
    brain = fresh_brain(base, 'brain')
    agent = brain / 'agents' / 'tro-ly.md'

    found = pv.liet_ke(pack)
    expect(
        'liệt kê đúng các năng lực trong gói',
        found['agents'] == ['tro-ly']
        and found['skills'] == ['viet-email']
        and found['workflows'] == ['quy-trinh'],
    )
    plan = pv.ke_hoach_cai(pack, str(brain))
    expect('kế hoạch cài báo đủ 3 mục sẽ thêm', len(plan['them']) == 3)
    expect('brain trống thì không có xung đột', not plan['xung_dot'])

    done = pv.cai('acme.x', pack, str(brain))
    expect('cài xong đủ 3 mục, không lỗi', len(done['them']) == 3 and not done['loi'])
    expect('agent được đặt đúng chỗ trong brain', agent.is_file())
    expect('workflow được đặt đúng chỗ', (brain / 'workflows' / 'quy-trinh.md').is_file())
    expect(
        'skill được chép nguyên thư mục', (brain / 'skills' / 'viet-email' / 'SKILL.md').is_file()
    )
    expect('sổ hiệu ứng nhớ brain đã ghi', pv.doc_so('acme.x').get('brain') == str(brain))

    newer = pv.cai('acme.x', make_pack(base / 'goi2', body='Nội dung MỚI của gói'), str(brain))
    expect('mục người dùng chưa đụng thì bản mới ghi đè được', len(newer['cap_nhat']) == 3)
    expect('và nội dung giờ là bản mới', 'MỚI' in text_of(agent))

    # Người dùng tự sửa agent: bản gói mới KHÔNG được chạm vào.
    agent.write_text('---\ntype: agent\n---\nTÔI TỰ SỬA CÁI NÀY\n', encoding='utf-8')
    third = pv.cai('acme.x', make_pack(base / 'goi3', body='Bản gói lần ba'), str(brain))
    expect(
        'mục người dùng ĐÃ SỬA bị bản mới bỏ qua',
        any('bạn đã sửa' in item['vi_sao'] for item in third['bo_qua']),
    )
    expect('chữ người dùng vẫn còn nguyên', 'TÔI TỰ SỬA' in text_of(agent))
    expect(
        'còn mục chưa sửa thì vẫn được cập nhật',
        'lần ba' in text_of(brain / 'workflows' / 'quy-trinh.md'),
    )

    plan = pv.ke_hoach_go('acme.x')
    expect(
        'kế hoạch gỡ chia rõ phần xoá và phần giữ', len(plan['xoa']) == 2 and len(plan['giu']) == 1
    )
    expect('phần giữ đúng là mục người dùng đã sửa', plan['giu'][0]['slug'] == 'tro-ly')

    gone = pv.go('acme.x')
    expect('gỡ xoá 2 mục chưa ai sửa', len(gone['da_xoa']) == 2)
    expect('và GIỮ mục người dùng đã sửa', gone['giu_lai'] == ['agents/tro-ly'])
    expect('agent đã sửa vẫn nằm trên đĩa', agent.is_file())
    expect('skill chưa sửa thì đã bị xoá', not (brain / 'skills' / 'viet-email').exists())
    expect('sổ hiệu ứng được dọn sạch', not pv.doc_so('acme.x'))


def name_clash(base, pack):
    brain = base / 'brain2'
    (brain / 'agents').mkdir(parents=True)
    mine = brain / 'agents' / 'tro-ly.md'
    theirs = brain / 'agents' / 'tro-ly-2.md'
    mine.write_text('CỦA NGƯỜI DÙNG\n', encoding='utf-8')
    done = pv.cai('acme.y', pack, str(brain))
    # Bỏ qua chỗ trùng một cách im lặng từng làm agent cài lại không bao giờ quay về.
    # Tệp của người dùng vẫn thắng; bản của gói nằm cạnh dưới một tên còn trống.
    expect(
        'trùng tên thì gói KHÔNG ghi đè, mà đặt bản của gói dưới tên mới',
        [item.get('slug') for item in done['doi_ten']] == ['tro-ly-2'] and theirs.is_file(),
    )
    expect('tệp người dùng còn y nguyên', 'CỦA NGƯỜI DÙNG' in text_of(mine))
    expect(
        'bản đổi tên có slug trong frontmatter trỏ về tên tệp mới',
        'slug: tro-ly-2' in text_of(theirs) or 'slug:' not in text_of(theirs),
    )
    expect('các mục không trùng vẫn cài bình thường', len(done['them']) == 2)
    again = pv.cai('acme.y', pack, str(brain))
    expect(
        'cài thêm lần nữa thì cập nhật đúng tro-ly-2, không sinh ra tro-ly-3',
        not again['doi_ten']
        and not (brain / 'agents' / 'tro-ly-3.md').exists()
        and len(again['cap_nhat']) == 3,
    )
    pv.go('acme.y')
    expect(
        'gỡ thì chỉ xoá bản của gói, tệp người dùng để yên', mine.is_file() and not theirs.exists()
    )


def rename_then_reinstall(base, pack):
    # Đúng ca chủ repo gặp: cài, đổi tên agent trong app, gỡ (bản đã sửa được giữ), rồi cài lại.
    brain = fresh_brain(base, 'brain4')
    pv.cai('acme.vu', pack, str(brain))
    agent = brain / 'agents' / 'tro-ly.md'
    copy = brain / 'agents' / 'tro-ly-2.md'
    agent.write_text(text_of(agent).replace('name: Trợ lý', 'name: Bống'), encoding='utf-8')
    gone = pv.go('acme.vu')
    expect(
        'đổi tên xong rồi gỡ: bản đổi tên vẫn được giữ',
        gone['giu_lai'] == ['agents/tro-ly'] and agent.is_file(),
    )
    back = pv.cai('acme.vu', pack, str(brain))
    expect(
        'cài lại sau khi đổi tên: trợ lý của gói quay về dưới tên mới, bản của bạn không đổi',
        copy.is_file() and 'Bống' in text_of(agent) and back['doi_ten'],
    )
    expect(
        'sổ vẫn còn ghi nó, nhờ vậy kho biết gói đang có',
        pv.con_lai('acme.vu') == {'placed': 3, 'present': 3},
    )
    # Xoá trong app mọi thứ gói đã đặt: Kho phải thôi báo "đã cài".
    copy.unlink()
    (brain / 'workflows' / 'quy-trinh.md').unlink()
    shutil.rmtree(brain / 'skills' / 'viet-email')
    expect('xoá sạch trong app thì sổ đếm còn 0 mục', pv.con_lai('acme.vu')['present'] == 0)
    again = pv.cai('acme.vu', pack, str(brain))
    expect(
        'cài lại sau khi xoá: đặt lại đúng tên lần trước',
        copy.is_file() and len(again['them']) == 3 and not again['doi_ten'],
    )
    pv.go('acme.vu')


def disabled_skill(base, pack):
    brain = fresh_brain(base, 'brain5')
    pv.cai('acme.sk', pack, str(brain))
    off = brain / 'skills' / '.disabled'
    off.mkdir()
    (brain / 'skills' / 'viet-email').replace(off / 'viet-email')
    mirror = brain / '.claude' / 'skills' / 'viet-email'
    mirror.mkdir(parents=True)
    (mirror / 'SKILL.md').write_text('x', encoding='utf-8')
    expect('skill đang tắt không bị đếm là đã xoá', pv.con_lai('acme.sk')['present'] == 3)
    done = pv.cai('acme.sk', pack, str(brain))
    expect(
        'cập nhật skill đang tắt thì ghi vào chỗ tắt, không thêm bản bật thứ hai',
        not (brain / 'skills' / 'viet-email').exists() and not done['doi_ten'],
    )
    pv.go('acme.sk')
    expect('gỡ thì xoá luôn skill đang tắt', not (off / 'viet-email').exists())
    expect('và xoá bản soi gương .claude/skills để Claude Code không nạp nữa', not mirror.exists())


def legacy_layout(base, pack):
    brain = base / 'brain6'
    old = brain / 'Naota' / 'agents'
    old.mkdir(parents=True)
    (old / 'cu.md').write_text('---\nname: Cũ\n---\nx\n', encoding='utf-8')
    pv.cai('acme.old', pack, str(brain))
    expect(
        'brain kiểu cũ: agent của gói vào Naota/agents, không lập agents/ làm khuất agent cũ',
        (old / 'tro-ly.md').is_file() and not (brain / 'agents').exists(),
    )
    pv.go('acme.old')


def line_endings(base, pack):
    # Ca từng cắn ở chỗ khác: trình soạn thảo trên Windows lưu lại tệp là đổi hết byte xuống dòng.
    # Hash không chuẩn hoá thì cứ người dùng Windows mở xem là gói tưởng "đã sửa" và ngừng cập nhật.
    brain = fresh_brain(base, 'brain3')
    pv.cai('acme.z', pack, str(brain))
    agent = brain / 'agents' / 'tro-ly.md'
    # Đưa về LF trước rồi mới sang CRLF: tệp ghi trên Windows CÓ THỂ đã là CRLF, đổi thẳng sẽ thành
    # CR CR LF, mà đó không phải ca cần đo.
    agent.write_bytes(agent.read_bytes().replace(b'\r\n', b'\n').replace(b'\n', b'\r\n'))
    plan = pv.ke_hoach_go('acme.z')
    expect(
        'chỉ đổi kiểu xuống dòng thì KHÔNG bị tính là người dùng đã sửa',
        any(item['slug'] == 'tro-ly' for item in plan['xoa']),
    )
    pv.go('acme.z')


with tempfile.TemporaryDirectory() as td:
    base = Path(td)
    saved_state_dir = pv.HIEU_UNG_DIR
    pv.HIEU_UNG_DIR = base / 'packs-state'
    try:
        pack = make_pack(base / 'goi')
        install_update_remove(base, pack)
        name_clash(base, pack)
        rename_then_reinstall(base, pack)
        disabled_skill(base, pack)
        legacy_layout(base, pack)
        line_endings(base, pack)
    finally:
        pv.HIEU_UNG_DIR = saved_state_dir

# ─────────────── Token cho kho riêng ───────────────
import config as cfgmod  # noqa: E402
import packs_fetch  # noqa: E402

expect('packs.tokens có trong danh sách trường mã hoá', 'packs.tokens.*' in cfgmod._SECRET_PATHS)
sample = {'packs': {'tokens': {'a.dev': 'x', 'b.dev': 'y'}}}
expect(
    'bộ duyệt secret hiểu được dấu *',
    [key for _path, key in cfgmod._secret_keys(sample, 'packs.tokens.*')] == ['a.dev', 'b.dev'],
)
expect(
    'đường dẫn không có * vẫn chạy như trước',
    cfgmod._secret_keys({'model': {'openrouter_key': 'k'}}, 'model.openrouter_key')[0][1]
    == 'openrouter_key',
)

real_read = cfgmod.read_settings
try:
    cfgmod.read_settings = lambda: {'packs': {'tokens': {'github.com': 'tk1', 'gitlab.com': 'tk2'}}}
    expect(
        'token được tra theo đúng tên máy',
        packs_fetch.token_cho('https://github.com/a/b.zip') == 'tk1',
    )
    expect('tên máy lạ thì không có token', packs_fetch.token_cho('https://khac.dev/x.zip') == '')
    expect(
        'GitHub nhận header Authorization',
        packs_fetch.header_xac_thuc('https://github.com/a') == {'Authorization': 'Bearer tk1'},
    )
    expect(
        'GitLab nhận header PRIVATE-TOKEN',
        packs_fetch.header_xac_thuc('https://gitlab.com/a') == {'PRIVATE-TOKEN': 'tk2'},
    )
finally:
    cfgmod.read_settings = real_read

fetch_src = text_of(SERVER / 'packs_fetch.py')
expect(
    'token gửi qua HEADER, không ghép vào URL',
    'header_xac_thuc' in fetch_src and '://' + '{tk}' not in fetch_src,
)
# Mang token của host cũ sang host mới là kiểu rò token kinh điển: chỉ một lần chuyển hướng do
# phía bên kia điều khiển là token đi theo luôn.
at = fetch_src.index('if httpx.URL(target).host != previous_host:')
window = fetch_src[at : at + 500]
expect(
    'bị chuyển hướng sang tên máy KHÁC thì gỡ bỏ header xác thực',
    'Authorization' in window and 'PRIVATE-TOKEN' in window,
)

route_src = text_of(SERVER / 'routes' / 'packs.py')
expect('có endpoint để quản lý token', "@router.post('/packs/token')" in route_src)
at = route_src.index('packs_token_list')
# Chỉ được trả TÊN MÁY, tuyệt đối không trả giá trị token. Soi riêng câu return chứ không quét cả
# thân hàm, vì chữ "token" còn nằm trong khoá `tokens` của dòng đọc cấu hình.
returns = [
    ln.strip() for ln in route_src[at : at + 500].splitlines() if ln.strip().startswith('return ')
]
leaks = [ln for ln in returns if 'tokens[' in ln or '.values()' in ln or 'tokens}' in ln]
expect(
    'danh sách token KHÔNG bao giờ lộ giá trị',
    "return {'hosts': sorted(tokens)}" in returns and not leaks,
)

# ─────────────── Nhãn nguồn và cảnh báo gói cộng đồng ───────────────
store_js = text_of(DASHBOARD / 'packs.js')
# Chữ tiếng Việt của trang kho đã dời sang từ điển i18n; giao diện chỉ gọi tw("khoa").
# Nên mỗi điều dưới đây kiểm ĐỦ HAI PHÍA: packs.js gọi đúng khoá, VÀ vi.json giữ đúng câu.
# Thiếu phía trước thì gỡ hẳn dòng chữ khỏi giao diện vẫn xanh; thiếu phía sau thì đổi câu sang
# nghĩa ngược lại vẫn xanh.
vi = json.loads(text_of(DASHBOARD / 'i18n' / 'vi.json'))


def vi_has(key, *parts):
    value = vi.get(key, '')
    return all(p in value for p in parts)


# Thẻ bỏ nhãn chính chủ / cộng đồng; gói cộng đồng còn bộ lọc riêng (bên dưới) và lời cảnh báo
# riêng trên màn hình xác nhận.
expect(
    'thẻ trong kho không còn nhãn chính chủ / cộng đồng',
    "tw('store.verified')" not in store_js
    and "tw('store.community')" in store_js
    and vi_has('store.community', 'cộng đồng'),
)
# Bộ lọc nguồn chuyển từ hàng tab riêng xuống cột nhóm bên trái (bố cục mới) nhưng KHÔNG được mất:
# kho càng lớn thì "chỉ xem hàng cộng đồng" càng là bộ lọc người ta tìm trước. ("Cộng đồng" ở đây là
# GIÁ TRỊ lọc, vừa đem so vừa là payload data-kho-nhom, nên cố ý không dịch và vẫn nằm trong .js.)
expect(
    'lọc riêng được hàng cộng đồng',
    'case GROUP_COMMUNITY:' in store_js and "const GROUP_COMMUNITY = 'Cộng đồng';" in store_js,
)
# Danh sách nhóm nuôi cả cột bên phải lẫn ô <select> trên điện thoại.
expect(
    'lối lọc ấy chỉ hiện khi kho thật sự có hàng cộng đồng',
    re.search(r'if \(community\) rows\.push\(\[GROUP_COMMUNITY', store_js) is not None,
)
expect(
    'gói cộng đồng có lời cảnh báo riêng ở màn hình xác nhận',
    "tw('store.inspect.community.body')" in store_js
    and vi_has('store.inspect.community.body', 'chưa qua ', 'kiểm duyệt'),
)
expect('màn hình xác nhận kể rõ gói sẽ ghi gì vào bộ não', 'vaultSummary' in store_js)
expect(
    'và nói rõ khi trùng tên thì Naota giữ bản của bạn',
    "tw('store.inspect.vault_note')" in store_js
    and vi_has('store.inspect.vault_note', 'giữ bản của bạn'),
)
expect(
    'hộp gỡ kể rõ thứ được giữ vì đã sửa',
    "tw('store.rm.kept')" in store_js and vi_has('store.rm.kept', 'Giữ lại vì bạn đã sửa'),
)
expect('lúc cài có gửi kèm brain đang mở', 'currentBrainPath' in store_js)

install_src = text_of(SERVER / 'pack_install.py')
expect('trình cài nhận brain để ghi năng lực vào', 'brain_root' in install_src)
expect('và gọi tới pack_vault khi gỡ', 'pack_vault.go(pid)' in install_src)

vault_src = text_of(SERVER / 'pack_vault.py')
expect(
    'dùng chung hash chuẩn hoá của system_sync, không tự viết bản thứ hai',
    'system_sync.skill_hash' in vault_src and 'system_sync._norm_text' in vault_src,
)

if failed:
    print(f'\nFAIL - test_goi_vao_brain: {len(failed)} lỗi: {failed}')
    sys.exit(1)
print('\nOK - test_goi_vao_brain: tất cả pass')
