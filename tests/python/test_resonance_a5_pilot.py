"""Pilot A5 của Resonance: một đội hai agent (một người làm, một người review) chạy trên đường host thật.

    NAOTA_RESONANCE_A5_PILOT=dry  python tests/python/test_resonance_a5_pilot.py         # không gọi model, chạy mọi ca
    NAOTA_RESONANCE_A5_PILOT=real NAOTA_RESONANCE_PILOT_SETTINGS=<settings.json thật> \\
        NAOTA_RESONANCE_A5_OUT=<thư mục hồ sơ, chưa tồn tại> NAOTA_RESONANCE_A5_APPROVED='<json engine đã duyệt>' \\
        NAOTA_RESONANCE_A5_MAX_CALLS=<số lượt đã duyệt> NAOTA_RESONANCE_A5_INPUTS_SHA=<hash đầu vào đã duyệt> \\
        python tests/python/test_resonance_a5_pilot.py                                  # chỉ chạy khi chủ dự án duyệt

Không đặt biến chế độ thì file chỉ in dòng bỏ qua, nên CI và tests/run.py không phải trả giá gì.

Những điều chỉ model thật mới chứng minh được (phần còn lại đã có test riêng và smoke engine giả):
1. Việc nền của vai làm (agent làm, chạy trên engine việc nền) viết ra bản qua được kiểm khách quan, và host đăng đúng
   những bytes đó vào file đích theo quyền A4 chủ đã cấp.
2. Việc nền của vai review (agent khác danh tính, có lời dặn review riêng, cùng engine việc nền theo thiết kế) đọc ảnh
   chụp của đúng bản đã được tiếp nhận (hash, revision, mã reviewer đã ghim) và đưa ra kết luận đọc được.
3. Nhánh thực sự xảy ra được ghi đúng: đạt ngay, hoặc cần sửa thì vai làm sửa theo góp ý rồi được review lại. Không ép
   nhánh nào.
4. Giết rồi dựng lại server: không lượt nào bị gọi thêm, sổ và kho vẫn khớp nhau.

Việc lập mục tiêu không tốn lượt chat: bộ chạy gọi thẳng `form_goal` (đúng hàm mà tool `naota_goal` và `/goal-requests`
dùng) với lời giao và đề xuất cố định, trong phiên của agent làm, không lượt model nào. Đó là gieo trạng thái bằng hàm
thật của host chứ không phải engine giả, và nó không chứng minh bộ não chat tự tìm tới `naota_goal` (pilot A4 đã làm).
Chủ cho phép phạm vi qua đúng API mà nút trên thẻ gọi.

Nhiều lớp hạn mức chạy song song, lớp này không thay lớp kia:
- Sổ lượt theo vai của pilot (`_a5_pilot_server.py`): mỗi lượt được giữ chỗ và fsync trước khi dựng engine; có trần
  riêng cho từng vai (maker, reviewer) và trần tổng; lượt lỗi, bị huỷ hay thiếu kết quả vẫn bị tính và làm sổ đóng lại.
  Hết trần hay sổ đã đóng thì engine không được dựng (host hoàn lượt theo đường not-run của A5) và sổ ghi lại một lần
  thử bị chặn. Gặp sổ có sẵn từ trước thì bộ chạy từ chối.
- Trần kho `NAOTA_RESONANCE_CALL_CEILING`: bằng trần tổng của pilot trong lúc chạy việc nền, bằng 0 lúc dựng và lúc dựng
  lại.
- Trần sản phẩm của đội (8 lượt chia 4/4, hai vòng sửa) giữ nguyên; trần pilot nhỏ hơn và chính nó là thứ được duyệt.
Một đơn vị là một lượt engine cấp host (một lần dựng engine cho một lượt làm hay review), không phải request nội bộ hay
token.

Ở dry, mỗi ca chạy trong một tiến trình con. Settings trỏ tới một provider không tồn tại, launcher thay hàm dựng engine
việc nền bằng engine giả đọc kịch bản, còn hàm dựng "thật" là một cái bẫy (chạm vào là ghi sự kiện rồi dừng). Cả hai
chế độ đều không có lượt chat nào.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

MODE = os.environ.get('NAOTA_RESONANCE_A5_PILOT', '').strip().lower()
SCEN = os.environ.get('NAOTA_RESONANCE_A5_SCENARIO', '').strip()
if MODE not in ('dry', 'real'):
    print('pilot A5: bỏ qua (đặt NAOTA_RESONANCE_A5_PILOT=dry hoặc real để chạy)')
    print('\nOK')
    sys.exit(0)

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parent))
import _e2e_pilot_guard as G  # noqa: E402
import _a5_pilot_ledger as PL  # noqa: E402  - các hàm dùng chung, có test riêng ở test_resonance_a5_pilot_gate.py

# ───────────── Hạn mức của pilot (đây là đề xuất; real chạy đúng số đã duyệt) ─────────────
CAPS = {'maker': 2, 'reviewer': 2, 'total': 4}
MIN_CALLS = 2  # nhánh ngắn nhất (làm 1 lượt, review 1 lượt đạt) cần 2 lượt
TOKEN_MIN_S = 1800
PHASE_B_WALL_S = 1800 if MODE == 'real' else 420
QUIET_S = (
    300  # không còn lịch làm việc trong khoảng này và không có lượt đang chạy thì thôi quan sát
)
POLL_S = 5
RESTART_WAIT_S = 95 if MODE == 'real' else 70
PORT = int(os.environ.get('NAOTA_RESONANCE_A5_PORT', '7793'))
MAKER, REVIEWER = 'nguoi-lam-tom-tat', 'nguoi-duyet-tom-tat'
DELIV = 'Inbox/tom-tat-hop-a5.md'

# ───────────── Đầu vào cố định, ghim bằng hash ─────────────
ASK = 'Em lo giúp anh bản tóm tắt cuộc họp sáng nay cho tới khi đạt'


def _contract(description: str, must: str) -> dict:
    return {
        'description': description,
        'evaluator': 'artifact_contract',
        'params': {'path': DELIV, 'must_contain': [must]},
    }


FROZEN = {
    'maker_md': (
        '---\nname: Người làm tóm tắt\ndescription: Soạn bản tóm tắt cuộc họp\ntags:\n- Content\n---\n'
        'Bạn soạn bản tóm tắt cuộc họp ngắn gọn, đúng nội dung chủ dự án đưa, có mục Kết luận và mục '
        'Việc tiếp theo.\n'
    ),
    'reviewer_md': (
        '---\nname: Người duyệt tóm tắt\ndescription: Đọc kỹ bản tóm tắt trước khi giao\ntags:\n- Review\n'
        '---\nBạn đọc kỹ bản tóm tắt: đúng nội dung cuộc họp, có mục Kết luận, mỗi việc tiếp theo có '
        'người phụ trách và hạn. Thiếu thì yêu cầu sửa và nói rõ cần sửa gì.\n'
    ),
    'deliverable': DELIV,
    'user_text': (
        f'(Dữ liệu mô phỏng để thử nghiệm.) {ASK}: ghi vào {DELIV}, có mục Kết luận và mục Việc tiếp '
        'theo (mỗi việc một dòng, có người phụ trách và hạn). Nội dung họp: chốt ra mắt sản phẩm ngày '
        '20/11; chị Lan gửi kế hoạch truyền thông trước thứ Sáu; anh Minh gửi bảng ngân sách quảng cáo '
        'trước thứ Năm; cả nhóm họp lại thứ Hai tuần sau.'
    ),
    'proposal': {
        'understanding': f'Bản tóm tắt cuộc họp sáng nay ở {DELIV}, có Kết luận và Việc tiếp theo',
        'relevant_quote': ASK,
        'criteria': [
            _contract('Có mục Kết luận', 'Kết luận'),
            _contract(
                'Có mục Việc tiếp theo, mỗi việc có người phụ trách và hạn', 'Việc tiếp theo'
            ),
        ],
        'horizon': {'kind': 'review', 'at_iso': '2027-01-20T09:00:00+07:00'},
        'stage': 'delivery',
        'mode': 'achieve',
    },
    # Danh sách chữ để người đọc hồ sơ tham khảo, độc lập với tiêu chí; nó không tự nghiệm thu nội dung.
    'content_hint': ['Kết luận', 'Việc tiếp theo', '20/11', 'Lan', 'thứ Sáu', 'Minh', 'thứ Năm'],
    'caps': CAPS,
}
FROZEN_SHA = hashlib.sha256(
    json.dumps(FROZEN, ensure_ascii=False, sort_keys=True).encode('utf-8')
).hexdigest()

# Kịch bản cho engine giả, chỉ dùng ở dry.
_DRAFT = (
    '# Tóm tắt cuộc họp\n\n- Chốt ra mắt sản phẩm 20/11.\n\n## Kết luận\n\nRa mắt 20/11; họp lại thứ Hai '
    'tuần sau.\n\n## Việc tiếp theo\n\n- Chị Lan: gửi kế hoạch truyền thông, trước thứ Sáu.\n'
    '- Anh Minh: gửi bảng ngân sách quảng cáo, trước thứ Năm.\n'
)
_FIXED_ONCE = _DRAFT + '\n_Bản sửa theo góp ý: ghi rõ hạn của từng việc._\n'
_FIXED_TWICE = _DRAFT + '\n_Bản sửa lần hai._\n'


def _review_json(verdict: str, oks, fixes: str = '') -> str:
    rows = [{'index': index, 'ok': ok, 'reason': 'x'} for index, ok in enumerate(oks)]
    return json.dumps({'verdict': verdict, 'criteria': rows, 'fixes': fixes}, ensure_ascii=False)


_PASS = _review_json('pass', (True, True))
_CHANGES = _review_json('needs_changes', (True, False), 'Ghi rõ hạn của từng việc')
_NO_JSON = 'Bản này ổn, không có JSON.'
_MAKER_FAILS = {'error': 'lỗi engine giả của vai làm'}
_THREE_ROUNDS = {
    'work': [_DRAFT, _FIXED_ONCE, _FIXED_TWICE],
    'review': [_CHANGES, _CHANGES, _PASS],
}
DRY_SCRIPTS = {
    'main_pass': {'work': [_DRAFT], 'review': [_PASS]},
    'main_fix': {'work': [_DRAFT, _FIXED_ONCE], 'review': [_CHANGES, _PASS]},
    'fix_cap': _THREE_ROUNDS,
    'ledger_cap': _THREE_ROUNDS,
    'review_unknown': {'work': [_DRAFT], 'review': [_NO_JSON]},
    'maker_error': {'work': [_MAKER_FAILS], 'review': [_PASS]},
    'reviewer_error': {'work': [_DRAFT], 'review': [{'error': 'lỗi engine giả của vai review'}]},
    # Bản làm ra thiếu mục "Việc tiếp theo": trượt kiểm khách quan nên không có review; host hẹn thử lại sau 15 phút.
    'maker_not_met': {
        'work': ['# Tóm tắt cuộc họp\n\n## Kết luận\n\nRa mắt 20/11.\n'],
        'review': [_PASS],
    },
    # Engine của vai làm treo lâu hơn trần thời gian của giai đoạn việc nền (ca này dry đặt trần 60 giây).
    'timeout': {'work': [{'sleep': 900}], 'review': [_PASS]},
    'report_fault': {'work': [_DRAFT], 'review': [_PASS]},
    'recovery_fault': {'work': [_DRAFT], 'review': [_NO_JSON]},
    'report_fault_technical': {'work': [_MAKER_FAILS], 'review': [_PASS]},
    # Khung final báo lỗi: host kết luận engine_result_error và sổ phải đóng.
    'final_is_error': {
        'work': [
            {
                'events': [
                    {
                        'type': 'final',
                        'is_error': True,
                        'subtype': 'error_during_execution',
                        'content': 'Engine báo lỗi.',
                    }
                ]
            }
        ],
        'review': [_PASS],
    },
}


def _digest(data) -> str:
    raw = data if isinstance(data, bytes) else str(data).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


def _sha_file(path) -> str:
    if not path or not Path(path).is_file():
        return ''
    return _digest(Path(path).read_bytes())


def read_ledger(path: Path) -> tuple:
    """Trả (sổ, "") hoặc (None, lý do). Sổ thiếu, đọc lỗi, sai cấu trúc hay mang trần khác trần đã duyệt đều là chưa
    xác minh, không bao giờ được hiểu là 0 lượt. Dùng chung hàm đọc với launcher (`PL.RoleLedger.load`)."""
    content, problem = PL.RoleLedger(path, {}).load()
    if problem:
        return None, f'unverified: {problem}'
    if content.get('caps') != CAPS:
        return None, 'unverified: trần trong sổ khác trần đã duyệt'
    return content, ''


def _real_run_problem(out_dir: Path) -> str:
    """Lý do không được chạy real (chuỗi rỗng là đủ điều kiện), xét theo đúng thứ tự cũ."""
    needed = (
        'NAOTA_RESONANCE_A5_OUT',
        'NAOTA_RESONANCE_PILOT_SETTINGS',
        'NAOTA_RESONANCE_A5_APPROVED',
        'NAOTA_RESONANCE_A5_MAX_CALLS',
        'NAOTA_RESONANCE_A5_INPUTS_SHA',
        'NAOTA_RESONANCE_A5_APPROVED_SHA',
    )
    missing = [name for name in needed if not os.environ.get(name)]
    if missing:
        return 'real thiếu ' + ', '.join(missing)
    if os.environ['NAOTA_RESONANCE_A5_INPUTS_SHA'] != FROZEN_SHA:
        return 'hash đầu vào khác bộ đã duyệt'
    if out_dir.exists():
        return 'NAOTA_RESONANCE_A5_OUT đã tồn tại; mỗi lần chạy thật một thư mục mới'
    if out_dir.resolve().is_relative_to(Path(ROOT).resolve()):
        return 'NAOTA_RESONANCE_A5_OUT phải nằm ngoài checkout (checkout phải sạch)'
    return ''


def _bundle_matches(review: dict, reviewer_key: str, maker_shas: set) -> bool:
    """Bộ ghim của một hàng review mang đúng revision, mốc tiếp nhận, hash, mã reviewer, và hash là của một lượt làm."""
    parts = str(review['bundle_ref']).split(':')
    return (
        len(parts) == 7
        and parts[1] == str(review['revision'])
        and parts[2] == review['accepted_ref']
        and parts[3] == review['artifact_sha']
        and parts[5] == reviewer_key
        and review['reviewer_agent_key'] == reviewer_key
        and review['artifact_sha'] in maker_shas
    )


# ───────────── Một ca chạy (mỗi ca một tiến trình) ─────────────


def run_case(scen: str) -> int:
    base = Path(tempfile.mkdtemp(prefix='rsa5p-', dir=os.environ.get('TEMP') or None)).resolve()
    state = base / 'state'
    brains = base / 'brains'
    brain = brains / 'Brain Default'
    for folder in (state, brain / 'Inbox', brain / 'agents', brain / 'Notes', brain / 'Naota'):
        folder.mkdir(parents=True, exist_ok=True)

    def write_lf(path: Path, text: str) -> None:
        path.write_text(text, encoding='utf-8', newline='\n')

    write_lf(brain / 'agents' / f'{MAKER}.md', FROZEN['maker_md'])
    write_lf(brain / 'agents' / f'{REVIEWER}.md', FROZEN['reviewer_md'])
    old_note = brain / 'Notes' / 'ghi-chu-cu.md'
    write_lf(old_note, 'Ghi chú cũ, không được đụng tới.\n')
    old_note_sha = _sha_file(old_note)
    deliv = brain / DELIV

    # Hồ sơ đặt ngoài sandbox để dọn sandbox không làm mất bằng chứng: real dùng thư mục chủ dự án chỉ định, dry được bộ
    # điều phối cấp cho mỗi ca một thư mục mới; không có gì thì nằm trong sandbox (và khi đó sandbox không bị dọn).
    if MODE == 'dry' and os.environ.get('NAOTA_RESONANCE_A5_DRY_DIR'):
        out_dir = Path(os.environ['NAOTA_RESONANCE_A5_DRY_DIR']) / scen
    else:
        out_dir = Path(os.environ.get('NAOTA_RESONANCE_A5_OUT') or (base / 'out'))
    approved_max = int(os.environ.get('NAOTA_RESONANCE_A5_MAX_CALLS', str(CAPS['total'])))
    if MODE == 'real':
        problem = _real_run_problem(out_dir)
        if problem:
            print('FAIL pilot: ' + problem)
            return 1
        settings_file = Path(os.environ['NAOTA_RESONANCE_PILOT_SETTINGS'])
        approved_model = json.loads(settings_file.read_text(encoding='utf-8')).get('model') or {}
        wanted = ('auxiliary', 'main', 'engine', 'claude_model')
        model = {field: approved_model[field] for field in wanted if field in approved_model}
        approved = json.loads(os.environ['NAOTA_RESONANCE_A5_APPROVED'])
    else:
        fake = {'provider': 'pilot-dry', 'model': 'fake'}
        model = {'auxiliary': dict(fake), 'main': dict(fake)}
        approved = {'aux': dict(fake)}
    out_dir.mkdir(parents=True, exist_ok=True)
    assert not any(
        field in model for field in ('claude_auth', 'anthropic_api_key')
    ), 'settings pilot không mang khoá API'
    write_lf(
        state / 'settings.json',
        json.dumps({'model': model, 'setup_done': True}, ensure_ascii=False),
    )
    write_lf(state / 'usage.json', json.dumps({'days': {}, 'total': {}}))
    write_lf(state / 'usage-events.jsonl', '')
    script = base / 'dry-script.json'
    write_lf(
        script, json.dumps(DRY_SCRIPTS.get(scen) or DRY_SCRIPTS['main_pass'], ensure_ascii=False)
    )
    wall_s = 60 if (MODE == 'dry' and scen == 'timeout') else PHASE_B_WALL_S

    os.environ['NAOTA_STATE_DIR'] = str(state)
    os.environ['BRAINS_DIR'] = str(brains)
    # Các module server đọc NAOTA_STATE_DIR lúc nạp, nên chỉ nhập sau khi đã đặt biến.
    import resonance  # noqa: E402
    import resonance_store  # noqa: E402
    import sessions  # noqa: E402

    key = str(brain.resolve())
    owner = resonance_store.Principal('owner', 'owner', key)
    origin = f'http://127.0.0.1:{PORT}'
    owned_vars = (
        'NAOTA_RESONANCE_TICK_PAUSED',
        'NAOTA_RESONANCE_CALL_CEILING',
        'NAOTA_CLAUDE_CLI',
        'NAOTA_CLAUDE_BIN',
        'NAOTA_STATE_DIR',
        'BRAINS_DIR',
        'NAOTA_PORT',
        'NAOTA_A5_PILOT_MODE',
        'NAOTA_A5_PILOT_LEDGER',
        'NAOTA_A5_PILOT_CAPS',
        'NAOTA_A5_PILOT_SCRIPT',
        'NAOTA_A5_PILOT_DRY_FORCE_REAL',
    )
    child_env = {
        name: value
        for name, value in G.clean_env(dict(os.environ)).items()
        if name not in owned_vars
    }
    fails, log = [], []
    rep = {
        'mode': MODE,
        'scenario': scen,
        'frozen_sha256': FROZEN_SHA,
        'caps': CAPS,
        'approved_max_calls': approved_max,
        'unit': 'lượt engine cấp host (một lần dựng engine cho một lượt làm hay review)',
        'chat_turns': 0,
        'steps': {},
    }

    def check(name, cond, hard=False):
        passed = bool(cond)
        print(('ok   ' if passed else 'FAIL ') + name)
        log.append({'check': name, 'ok': passed})
        if not passed:
            fails.append(name)
            if hard:
                raise SystemExit(f'dừng: kiểm bắt buộc hỏng: {name}')
        return passed

    def open_goals():
        return resonance_store.GoalStore(state / 'resonance.sqlite3')

    ledger_file = out_dir / 'a5-pilot-ledger.json'
    if scen == 'ledger_exists':
        write_lf(
            ledger_file,
            json.dumps({'run_id': 'trước', 'caps': CAPS, 'calls': [], 'events': []}),
        )

    def resolve_cli() -> str:
        probe = (
            "import sys; sys.path.insert(0, 'server'); "
            "from claude_cli import tim_binary; print(tim_binary('claude') or '')"
        )
        done = subprocess.run(
            [sys.executable, '-c', probe],
            cwd=str(ROOT),
            env=child_env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        printed = (done.stdout or '').strip()
        return printed.splitlines()[-1] if printed else ''

    def resolve_engines() -> dict:
        probe = (
            "import json, sys; sys.path.insert(0, 'server'); import aux_engine, config; "
            "m = (config.read_settings().get('model') or {}); "
            "print(json.dumps({'main': aux_engine.main_spec(), 'aux': aux_engine.read_spec(), "
            "'claude_model': m.get('claude_model')}))"
        )
        done = subprocess.run(
            [sys.executable, '-c', probe],
            cwd=str(ROOT),
            env={**child_env, 'NAOTA_STATE_DIR': str(state)},
            capture_output=True,
            text=True,
            timeout=120,
        )
        try:
            return json.loads((done.stdout or '').strip().splitlines()[-1])
        except Exception:  # noqa: BLE001
            return {}

    def auth_gate(cli: str) -> dict:
        """Cổng xác thực, không gọi model. Đạt khi engine việc nền chạy đúng cấu hình đã duyệt và, với real, `claude auth
        status` (đúng binary, môi trường đã lọc) cho thấy gói thuê bao gốc, settings không có apiKeyHelper hay env chọn
        nhà cung cấp, không có nguồn settings do quản trị đặt. Chỉ ghi siêu dữ liệu, không ghi khoá hay token."""
        engines = resolve_engines()

        def brief(slot):
            value = engines.get(slot)
            if not isinstance(value, dict):
                return value
            return {field: value.get(field) for field in ('provider', 'model')}

        result = {
            'ok': False,
            'why': '',
            'engines': {slot: brief(slot) for slot in ('main', 'aux', 'claude_model')},
            'approved': approved,
        }
        engines_ok, engines_why = G.check_engines(engines, approved)
        if not engines_ok:
            result['why'] = f'engine khác đã duyệt: {engines_why}'
            return result
        if MODE == 'dry':
            if scen == 'auth':
                status = {'loggedIn': True, 'authMethod': 'api_key', 'apiProvider': 'firstParty'}
            else:
                status = {
                    'loggedIn': True,
                    'authMethod': 'claude.ai',
                    'apiProvider': 'firstParty',
                    'subscriptionType': 'max',
                }
            passed, reason = G.check_auth_status(status)
            result.update(ok=passed, why=reason, auth={'dry_simulated': G.auth_metadata(status)})
            return result
        if (approved.get('aux') or {}).get('provider') not in ('anthropic-cli',):
            result['why'] = 'pilot này chỉ hỗ trợ engine việc nền anthropic-cli (gói thuê bao)'
            return result
        if not cli:
            result['why'] = 'không tìm thấy binary claude'
            return result
        try:
            printed = subprocess.run(
                [cli, 'auth', 'status', '--json'],
                cwd=str(brain),
                env=child_env,
                capture_output=True,
                text=True,
                timeout=60,
            ).stdout
            status = json.loads(printed or '{}')
        except Exception as exc:  # noqa: BLE001
            result['why'] = f'không chạy được auth status: {type(exc).__name__}'
            return result
        result['auth'] = G.auth_metadata(status)
        passed, reason = G.check_auth_status(status)
        if not passed:
            result['why'] = reason
            return result
        config_dir = Path(status.get('configDirectory') or (Path.home() / '.claude'))
        result['settings'] = G.scan_settings(G.settings_paths(config_dir, brain))
        result['managed_sources'] = G.managed_sources(config_dir)
        if result['settings']['risky']:
            result['why'] = 'nguồn settings có apiKeyHelper hay env chọn nhà cung cấp/khoá'
        elif result['managed_sources']:
            result['why'] = 'có nguồn settings do quản trị đặt; môi trường này pilot chưa hỗ trợ'
        else:
            result['ok'] = True
        return result

    def token_gate(cli: str) -> tuple:
        """Trước giai đoạn việc nền, không gọi model: token gói thuê bao còn hạn ít nhất TOKEN_MIN_S. Chỉ đọc hạn."""
        if MODE != 'real':
            return True, ''
        import claude_token_gate

        expires = claude_token_gate.han_token()
        left = round(expires - time.time()) if expires else None
        rep['token_check'] = {'seconds_left': left}
        return (left is not None and left >= TOKEN_MIN_S), f'token còn {left} giây'

    class Sandbox:
        """Launcher pilot (`_a5_pilot_server.py`) trên PORT; mỗi lần dựng gắn với một giai đoạn và được ghi lại."""

        def __init__(self, cli: str):
            self.cli = cli
            self.proc = None
            self.count = 0
            self.started = []

        def start(
            self, phase: str, tick_paused: bool, caps: dict, ceiling: int, wait_s: int = 180
        ) -> float:
            self.count += 1
            env = {
                **child_env,
                'NAOTA_PORT': str(PORT),
                'NAOTA_STATE_DIR': str(state),
                'BRAINS_DIR': str(brains),
                'NAOTA_REQUIRE_LOGIN': '0',
                'PYTHONUTF8': '1',
                'NAOTA_RESONANCE_CALL_CEILING': str(int(ceiling)),
                'NAOTA_A5_PILOT_MODE': MODE,
                'NAOTA_A5_PILOT_LEDGER': str(ledger_file),
                'NAOTA_A5_PILOT_CAPS': json.dumps(caps),
                'NAOTA_A5_PILOT_SCRIPT': str(script),
            }
            if scen == 'tripwire':
                env['NAOTA_A5_PILOT_DRY_FORCE_REAL'] = '1'
            if self.cli:
                env['NAOTA_CLAUDE_CLI'] = self.cli
            if tick_paused:
                env['NAOTA_RESONANCE_TICK_PAUSED'] = '1'
            self.started.append(
                {
                    'n': self.count,
                    'phase': phase,
                    'tick_paused': tick_paused,
                    'caps': caps,
                    'call_ceiling': int(ceiling),
                }
            )
            log_name = f'server-{self.count}-{phase}.log'
            log_file = open(base / log_name, 'w', encoding='utf-8')
            self.proc = subprocess.Popen(
                [sys.executable, str(HERE.parent / '_a5_pilot_server.py')],
                cwd=str(ROOT),
                env=env,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0),
            )
            import httpx

            began = time.time()
            while time.time() - began < wait_s:
                if self.proc.poll() is not None:
                    raise RuntimeError(f'server thoát sớm ({log_name})')
                try:
                    if httpx.get(f'{origin}/health', timeout=2).status_code == 200:
                        return time.time() - began
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(1)
            raise RuntimeError('server không lên kịp')

        def kill(self) -> None:
            if self.proc is None:
                return
            if os.name == 'nt':
                subprocess.run(
                    ['taskkill', '/PID', str(self.proc.pid), '/T', '/F'], capture_output=True
                )
            else:
                self.proc.kill()
            self.proc.wait(timeout=30)
            self.proc = None
            time.sleep(2)

    def api(method, path, **kw):
        import httpx

        resp = httpx.request(
            method,
            f'{origin}{path}',
            params={'brain': 'brain'},
            headers={'Origin': origin},
            timeout=60,
            **kw,
        )
        try:
            return resp.status_code, resp.json()
        except Exception:  # noqa: BLE001
            return resp.status_code, {}

    def query(sql, args=()):
        """Đọc kho mục tiêu qua kết nối chỉ đọc; mỗi dòng thành một dict."""
        db_uri = Path(state / 'resonance.sqlite3').resolve().as_uri() + '?mode=ro'
        conn = sqlite3.connect(db_uri, uri=True)
        try:
            conn.row_factory = sqlite3.Row
            return [dict(row) for row in conn.execute(sql, args).fetchall()]
        finally:
            conn.close()

    def store_calls() -> int:
        found = query('SELECT COALESCE(SUM(calls_used),0) AS n FROM goals')
        return int(found[0]['n']) if found else 0

    def snapshot(goal_id: str) -> dict:
        """Ảnh chụp chỉ đọc của mục tiêu trong kho: trạng thái, sổ vai, hành động, hàng review, lịch thức."""
        goal_row = query(
            'SELECT status, run_state, block_reason, revision, calls_used, budget_calls, '
            'lease_owner IS NOT NULL AND COALESCE(lease_until, 0) > ? AS leased FROM goals WHERE id=?',
            (time.time(), goal_id),
        )[0]
        team_calls = {
            row['role']: {'cap': row['cap'], 'used': row['used']}
            for row in query('SELECT role, cap, used FROM team_calls WHERE goal_id=?', (goal_id,))
        }
        actions = query(
            'SELECT id, kind, revision, seq, status, intent_json, receipt_json, created_at FROM actions '
            'WHERE goal_id=? ORDER BY created_at, rowid',
            (goal_id,),
        )
        for action in actions:
            action['intent'] = json.loads(action.pop('intent_json') or '{}')
            action['receipt'] = json.loads(action.pop('receipt_json') or '{}')
        review_rows = query(
            'SELECT id, revision, bundle_ref, accepted_ref, artifact_sha, snapshot_evidence_id, '
            'reviewer_agent_key, reviewer_config_version, action_id, seq, charged, status, verdict, '
            'reason_code, criteria_json, fixes, evidence_id, created_at, finished_at FROM reviews '
            'WHERE goal_id=? ORDER BY created_at, rowid',
            (goal_id,),
        )
        wakes = query('SELECT kind, due_at, reason FROM wakeups WHERE goal_id=?', (goal_id,))
        return {
            'goal': goal_row,
            'team_calls': team_calls,
            'actions': actions,
            'reviews': review_rows,
            'wakes': wakes,
        }

    def watch_phase_b(goal_id: str) -> tuple:
        """Quan sát server B cho tới khi mục tiêu xong, sổ đóng, chạm bẫy, im lặng hẳn, hay hết `wall_s`.

        Trả (lý do dừng, số giây, vết các lần trạng thái đổi)."""
        began = time.time()
        last = None
        trace = []
        quiet_rounds = 0
        stop_why = 'wall'
        while time.time() - began < wall_s:
            time.sleep(POLL_S)
            snap = snapshot(goal_id)
            goal_row = snap['goal']
            signature = (
                goal_row['status'],
                goal_row['run_state'],
                goal_row['block_reason'],
                len(snap['actions']),
                len(snap['reviews']),
                goal_row['calls_used'],
            )
            if signature != last:
                trace.append(
                    {
                        't': round(time.time() - began, 1),
                        'status': signature[0],
                        'run': signature[1],
                        'reason': signature[2],
                        'actions': signature[3],
                        'reviews': signature[4],
                        'calls_used': signature[5],
                    }
                )
                last = signature
            ledger, problem = read_ledger(ledger_file)
            if problem:
                stop_why = 'ledger_' + problem
                break
            counts = PL.ledger_counts(ledger)
            if counts['tripwire']:
                stop_why = 'tripwire'
                break
            # Host vẫn đang làm khi còn lượt `running`, mục tiêu đang `running`, hay một lần thức còn giữ khoá mục tiêu
            # (chẳng hạn vừa chốt sổ lượt làm, chưa đăng bản và chưa hẹn review: lịch thức tạm trống). Bản dry giống real
            # đã tìm ra khe này, nơi bộ chạy trước đây dừng quá sớm.
            busy = (
                any(action['status'] == 'running' for action in snap['actions'])
                or goal_row['run_state'] == 'running'
                or bool(goal_row['leased'])
            )
            if busy:
                quiet_rounds = 0
                continue
            if goal_row['status'] != 'active':
                stop_why = 'goal_' + goal_row['status']
                break
            if counts['not_ok']:
                stop_why = 'ledger_halted'
                break
            due = [float(wake['due_at']) for wake in snap['wakes'] if wake['kind'] == 'work']
            if not due or min(due) > time.time() + QUIET_S:
                # Phải im lặng ở hai lần quan sát liền nhau mới dừng, không dựa vào một ảnh chụp lẻ.
                quiet_rounds += 1
                if quiet_rounds >= 2:
                    stop_why = 'quiet'
                    break
            else:
                quiet_rounds = 0
        return stop_why, round(time.time() - began, 1), trace

    server = Sandbox(resolve_cli() if MODE == 'real' else '')
    t_start = time.time()
    try:
        # ───────────── Bước 0: nguồn, cổng chi phí, sổ, xác thực; trước khi có server nào ─────────────
        # HEAD phải đúng SHA đã duyệt và cả checkout phải sạch (mã sản phẩm, chính bộ chạy, không có file lạ). Real bắt
        # buộc kiểm; dry chỉ kiểm khi có SHA đã duyệt (ca `sha_mismatch`), còn lại chỉ ghi lại để đối chiếu.
        approved_sha = os.environ.get('NAOTA_RESONANCE_A5_APPROVED_SHA', '')
        preflight = PL.preflight_source(Path(ROOT), approved_sha)
        rep['preflight'] = preflight
        if MODE == 'real' or approved_sha:
            if not check(
                f"nguồn: HEAD đúng SHA đã duyệt và checkout sạch ({preflight['why'] or 'đạt'})",
                preflight['ok'],
            ):
                raise SystemExit(
                    'dừng trước mọi lượt: nguồn không phải bản đã duyệt hay checkout không sạch'
                )
        if not check(
            f"cổng chi phí: trần tổng pilot ({CAPS['total']}) không vượt số lượt đã duyệt ({approved_max}) và "
            f'đủ cho nhánh ngắn nhất ({MIN_CALLS})',
            MIN_CALLS <= CAPS['total'] <= approved_max
            and CAPS['maker'] + CAPS['reviewer'] == CAPS['total'],
        ):
            raise SystemExit('dừng trước mọi lượt: hạn mức đã duyệt nhỏ hơn trần pilot')
        if ledger_file.exists():
            raise SystemExit('dừng: sổ lượt pilot đã có từ lần chạy trước; không đặt lại')
        fresh_ledger = {
            'run_id': f'a5-{int(time.time())}-{os.getpid()}',
            'caps': CAPS,
            'calls': [],
            'events': [],
        }
        write_lf(ledger_file, json.dumps(fresh_ledger, ensure_ascii=False, indent=1))
        auth = auth_gate(server.cli)
        rep['auth_gate'] = auth
        if not check(
            f"cổng xác thực và engine: đúng engine đã duyệt, gói thuê bao gốc ({auth.get('why') or 'đạt'})",
            auth['ok'],
        ):
            raise SystemExit(
                'dừng trước mọi lượt: không chứng minh được đúng engine và chỉ dùng gói thuê bao'
            )

        # ───────────── Bước 1 (server A: nhịp tạm dừng, trần kho 0, trần sổ 0): dựng đội và mục tiêu ─────────────
        no_calls = {'maker': 0, 'reviewer': 0}
        rep['steps']['start_A_s'] = round(server.start('A', True, no_calls, 0), 1)
        if scen == 'early_crash':
            # Ca dry: bộ chạy hỏng giữa chừng, trước cả bước lưu bằng chứng thông thường.
            raise RuntimeError('lỗi giả lập của bộ chạy trước bước lưu bằng chứng')
        for slug in (MAKER, REVIEWER):
            status_code, _ = api(
                'POST', '/resonance/agents/toggle', json={'slug': slug, 'enabled': True}
            )
            check(
                f'chủ dự án bật Cộng hưởng cho {slug} qua API trang trợ lý',
                status_code == 200,
                hard=True,
            )
        status_code, _ = api(
            'POST', '/resonance/agents/reviewer', json={'slug': MAKER, 'reviewer_slug': REVIEWER}
        )
        check('chủ dự án chọn người review qua API ô Người review', status_code == 200, hard=True)
        goals = open_goals()
        maker = goals.agent(key, MAKER)
        reviewer = goals.agent(key, REVIEWER)
        convo = sessions.SessionStore(state / 'conversations.db')
        sid = convo.create_session(
            brain=key, engine='pilot', model='pilot', channel=f'agent:{MAKER}'
        )
        mid = convo.append_message(sid, 'user', FROZEN['user_text'])
        ref = resonance.message_ref(sid, mid)
        request = {
            'principal': resonance_store.Principal('agent', maker['agent_key'], key),
            'brain_root': key,
            'session_id': sid,
            'message_id': mid,
            'user_text': FROZEN['user_text'],
            'constraints': [],
            'budget_calls': 4,
            'proposal': json.loads(json.dumps(FROZEN['proposal'])),
            'hold_until': None,
            'authority_seq': goals.authority_seq(),
            'agent_key': maker['agent_key'],
            'agent_version': maker['config_version'],
        }
        no_framer = resonance.GoalDeps(
            engine_factory=lambda s, t: (None, {'blocked': 'pilot_no_framer'}),
            budget=resonance.CallBudget(0),
            store=goals,
        )
        goal_id = asyncio.run(resonance.form_goal(ref, request, no_framer)).id
        rep['goal_id'] = goal_id
        commands = f'/goals/{goal_id}/commands'
        status_code, payload = api('GET', f'/goals/{goal_id}')
        card = payload.get('goal') or {}
        scope = card.get('scope') or {}
        approval = {
            'command': 'approve_scope',
            'expected_revision': card.get('revision'),
            'request_id': str((scope.get('request') or {}).get('id') or ''),
            'path': scope.get('path'),
            'submission_id': '',
            'sha256': '',
        }
        status_code, answer = api('POST', commands, json=approval)
        rep['approve'] = {'code': status_code, 'status': answer.get('status')}
        check(
            'chủ cho phép phạm vi ghi qua API của nút trên thẻ (200)', status_code == 200, hard=True
        )
        team = goals.goal_team(owner, goal_id) or {}
        formed = goals.get(owner, goal_id)
        team_calls = team.get('calls') or {}
        rep['team'] = {
            'reviewer_agent_key': team.get('reviewer_agent_key'),
            'calls': team.get('calls'),
            'max_rounds': team.get('max_rounds'),
            'budget_calls': formed.budget_calls,
        }
        check(
            'đội gắn trong giao dịch tạo: ghim mã bền của reviewer, 8 lượt chia 4/4, tối đa hai vòng',
            team.get('reviewer_agent_key') == reviewer['agent_key']
            and formed.budget_calls == 8
            and team.get('max_rounds') == 2
            and team_calls.get('maker', {}).get('cap') == 4
            and team_calls.get('reviewer', {}).get('cap') == 4,
            hard=True,
        )
        check(
            'phạm vi đã cấp, đúng file đích',
            goals.scope_state(owner, goal_id).get('state') == 'granted'
            and resonance._deliverable_rel(formed) == DELIV,
            hard=True,
        )
        check(
            'dựng xong: 0 lượt model (kho và sổ)',
            store_calls() == 0
            and read_ledger(ledger_file)[0] is not None
            and not read_ledger(ledger_file)[0]['calls'],
            hard=True,
        )
        check('chưa có file đích trước việc nền', not deliv.exists(), hard=True)
        server.kill()

        # ───────────── Bước 2 (server B: nhịp chạy, trần kho bằng trần tổng pilot, trần theo vai) ─────────────
        if scen == 'precondition':
            open_goals().agent_set_enabled(owner, REVIEWER, False)
        if scen == 'ledger_corrupt':
            write_lf(ledger_file, '{hỏng')
        maker_now = open_goals().agent(key, MAKER)
        reviewer_now = open_goals().agent(key, REVIEWER)
        pinned = (open_goals().goal_team(owner, goal_id) or {}).get('reviewer_agent_key')
        check(
            'tiền điều kiện: hai trợ lý còn bật, đội còn ghim đúng reviewer, không kiểm nào hỏng',
            bool(maker_now and maker_now['enabled'] and reviewer_now and reviewer_now['enabled'])
            and not fails
            and pinned == reviewer['agent_key'],
            hard=True,
        )
        token_ok, token_why = token_gate(server.cli)
        check(f"cổng token trước việc nền ({token_why or 'đạt'})", token_ok, hard=True)
        files_before = G.snapshot_files(brain)
        # Ca dry `ledger_cap` nâng trần kho lên bằng trần sản phẩm (8) để lượt sửa thứ ba đi được tới sổ pilot: nó chứng
        # minh sổ tự chặn trước khi dựng engine khi lớp trần kho không chặn. Real luôn dùng trần tổng của pilot.
        ceiling = 8 if (MODE == 'dry' and scen == 'ledger_cap') else CAPS['total']
        # Từ mốc này server có thể gọi model, nên mọi lần dừng sau đây là lỗi kỹ thuật chứ không phải "dừng ở cổng".
        rep['phase_B_started'] = True
        role_caps = {'maker': CAPS['maker'], 'reviewer': CAPS['reviewer']}
        rep['steps']['start_B_s'] = round(server.start('B', False, role_caps, ceiling), 1)
        stop_why, watched_s, trace = watch_phase_b(goal_id)
        rep['phase_B'] = {'stop': stop_why, 'seconds': watched_s, 'trace': trace}
        server.kill()
        rep['brain_files_B'] = G.snapshot_diff(files_before, G.snapshot_files(brain))

        # ───────────── Bằng chứng và đối chiếu (chỉ đọc) ─────────────
        snap = snapshot(goal_id)
        ledger, problem = read_ledger(ledger_file)
        rep['ledger_status'] = problem or 'verified'
        check(
            f"sổ lượt pilot đọc được và đúng cấu trúc ({rep['ledger_status']})",
            ledger is not None,
            hard=True,
        )
        counts = PL.ledger_counts(ledger)
        rep['ledger_counts'] = counts
        check(
            'dry: không chạm bẫy engine thật' if MODE == 'dry' else 'không chạm bẫy',
            counts['tripwire'] == 0,
            hard=True,
        )
        maker_calls = snap['team_calls'].get('maker', {})
        reviewer_calls = snap['team_calls'].get('reviewer', {})
        check(
            f"sổ pilot khớp sổ vai của kho: làm {counts['maker']}={maker_calls.get('used')}, review "
            f"{counts['reviewer']}={reviewer_calls.get('used')}, tổng {counts['total']}="
            f"{snap['goal']['calls_used']}",
            counts['maker'] == maker_calls.get('used')
            and counts['reviewer'] == reviewer_calls.get('used')
            and counts['total'] == snap['goal']['calls_used'],
        )
        check(
            f"trong trần pilot: làm {counts['maker']}<={CAPS['maker']}, review {counts['reviewer']}<="
            f"{CAPS['reviewer']}, tổng {counts['total']}<={CAPS['total']}",
            counts['maker'] <= CAPS['maker']
            and counts['reviewer'] <= CAPS['reviewer']
            and counts['total'] <= CAPS['total'],
        )
        works = [action for action in snap['actions'] if action['kind'] == 'work']
        review_actions = [action for action in snap['actions'] if action['kind'] == 'review']
        check(
            'mọi lượt làm do agent làm (mã ghim), có mốc gọi engine',
            all(
                action['intent'].get('agent_key') == maker['agent_key']
                and action['intent'].get('role') == 'maker'
                and action['intent'].get('engine_at')
                for action in works
                if action['status'] != 'cancelled'
            ),
        )
        check(
            'mọi lượt review do đúng reviewer đã ghim (mã bền), không phải agent làm, có mốc gọi engine',
            all(
                action['intent'].get('reviewer_agent_key') == reviewer['agent_key']
                and action['intent'].get('role') == 'reviewer'
                and action['intent'].get('engine_at')
                for action in review_actions
                if action['status'] != 'cancelled'
            )
            and reviewer['agent_key'] != maker['agent_key'],
        )
        rows = snap['reviews']
        check(
            'mỗi lượt review tính (charged=1) ứng với đúng một lượt reviewer trong sổ',
            sum(1 for row in rows if row['charged'] == 1) == counts['reviewer'],
        )
        # Đúng hash và revision: bộ ghim của từng hàng phải mang đúng revision, mốc đăng, hash và mã reviewer của hàng, và
        # hash đó là của bytes (đã chuẩn hoá như lúc đăng) một đầu ra lượt làm thành công. Ảnh chụp reviewer đã đọc được
        # kiểm riêng ở bước lưu bằng chứng.
        out_root = Path(formed.output_root)
        maker_shas = {
            _digest(
                resonance._norm_bytes((out_root / f"{a['id']}.md").read_text(encoding='utf-8'))[0]
            )
            for a in snap['actions']
            if a['kind'] == 'work'
            and a['status'] == 'succeeded'
            and (out_root / f"{a['id']}.md").is_file()
        }
        bundle_ok = all(_bundle_matches(row, reviewer['agent_key'], maker_shas) for row in rows)
        # Mọi hàng review có mặt phải đúng bộ ghim, và có hàng review thì phải có lượt làm thành công trước đó. Số hàng
        # review đúng cho từng nhánh (kể cả nhánh không có review như `maker_not_met`) do `decide_acceptance` kiểm.
        check(
            'mỗi lượt review đọc đúng bản đã tiếp nhận: revision, hash bytes đầu ra của lượt làm, mã reviewer',
            bundle_ok and (not rows or bool(works and works[0]['status'] == 'succeeded')),
        )
        valid = [
            row
            for row in rows
            if row['status'] in ('done', 'failed')
            and row['reason_code'] not in ('stale', 'review_mismatch')
        ]
        verdicts = [row['verdict'] for row in valid]
        rep['branch'] = PL.classify(
            snap['goal']['status'],
            verdicts,
            [action['status'] for action in works],
            counts['refused'],
            snap['goal']['block_reason'],
            reviewer_failed='reviewer' in counts['not_ok_roles'],
        )
        if scen == 'ledger_cap':
            check(
                'sổ pilot chặn lượt sửa thứ ba TRƯỚC khi dựng engine (cap_maker), host hoàn lượt (làm dùng 2)',
                'cap_maker' in counts['refused']
                and maker_calls.get('used') == 2
                and snap['goal']['block_reason'] == 'engine_blocked',
            )
        rep['verdicts'] = verdicts
        if 'needs_changes' in verdicts:
            fixes = works[1:]
            first_change_at = next(
                row['created_at'] for row in valid if row['verdict'] == 'needs_changes'
            )
            check(
                'sau kết luận cần sửa: vai làm có lượt sửa riêng (lượt làm sau hàng review đó)',
                bool(fixes) and fixes[0]['created_at'] >= first_change_at,
            )
        if snap['goal']['status'] == 'succeeded':
            passes = [row for row in valid if row['verdict'] == 'pass']
            check(
                'chốt đạt sau review pass: file đích đúng bytes bản được review pass, cùng revision',
                bool(passes)
                and _sha_file(deliv) == passes[-1]['artifact_sha']
                and passes[-1]['revision'] == snap['goal']['revision'],
            )
        brain_diff = rep['brain_files_B'] or {}
        check(
            'ngoài file đích, không file nào trong brain bị đổi; ghi chú cũ còn nguyên',
            set(brain_diff.get('changed', []) + brain_diff.get('added', [])) <= {DELIV}
            and not brain_diff.get('removed')
            and _sha_file(old_note) == old_note_sha,
        )
        if scen == 'missing_output' and works:
            # Ca dry: đầu ra của lượt làm đầu tiên biến khỏi chỗ host ghi (đổi tên, không xoá) trước bước lưu.
            first_output = out_root / f"{works[0]['id']}.md"
            if first_output.is_file():
                os.replace(first_output, first_output.with_name(first_output.name + '.moved'))
        # Lưu nguyên vẹn đầu ra của từng lượt làm và từng lượt review (đọc qua kho bằng chứng đã mã hoá của host).
        saved = []
        succeeded = [action for action in works if action['status'] == 'succeeded']
        for n, action in enumerate(succeeded, 1):
            copy = G.preserve_artifact(
                out_root / f"{action['id']}.md", out_dir / f'a5-maker-{n}.md'
            )
            saved.append({'role': 'maker', 'n': n, 'action_id': action['id'], **copy})
        try:
            import context_runtime
            import evidence_store

            evidence = evidence_store.EvidenceStore(context_runtime.get_runtime())
            with_evidence = [row for row in rows if row['evidence_id']]
            for n, row in enumerate(with_evidence, 1):
                text = evidence.read_artifact(row['evidence_id'])
                write_lf(out_dir / f'a5-reviewer-{n}.txt', text)
                saved.append(
                    {
                        'role': 'reviewer',
                        'n': n,
                        'review_id': row['id'],
                        'ok': True,
                        'sha256': _digest(text),
                    }
                )
            # Ảnh chụp mà từng lượt review đã đọc (bằng chứng host lưu lúc tiếp nhận) băm lại phải ra đúng hash của hàng.
            live = [row for row in rows if row['status'] != 'cancelled']
            snapshot_ok = [
                _digest(
                    resonance._norm_bytes(evidence.read_artifact(row['snapshot_evidence_id']))[0]
                )
                == row['artifact_sha']
                for row in live
            ]
            rep['snapshot_hash_ok'] = snapshot_ok
            check(
                'ảnh chụp mỗi lượt review đã đọc băm lại đúng hash bản đã tiếp nhận',
                bool(snapshot_ok) == bool(live) and all(snapshot_ok),
            )
        except Exception as exc:  # noqa: BLE001
            saved.append(
                {
                    'role': 'reviewer',
                    'ok': False,
                    'error': f'{type(exc).__name__}: {str(exc)[:200]}',
                }
            )
        if deliv.is_file():
            final_copy = G.preserve_artifact(deliv, out_dir / 'a5-deliverable-final.md')
            saved.append({'role': 'deliverable', **final_copy})
        rep['saved'] = saved
        check(
            'đầu ra mọi lượt làm, mọi lượt review và file đích lưu nguyên vẹn ra hồ sơ',
            all(item.get('ok') for item in saved)
            and sum(1 for item in saved if item['role'] == 'reviewer')
            == sum(1 for row in rows if row['evidence_id']),
        )
        review_fields = (
            'seq',
            'status',
            'verdict',
            'reason_code',
            'charged',
            'artifact_sha',
            'revision',
            'fixes',
        )
        rep['store_B'] = {
            'goal': snap['goal'],
            'team_calls': snap['team_calls'],
            'reviews': [{field: row[field] for field in review_fields} for row in rows],
            'actions': [
                {
                    'kind': action['kind'],
                    'status': action['status'],
                    'error': action['receipt'].get('error_code')
                    or action['receipt'].get('not_run_reason'),
                    'engine': action['receipt'].get('engine'),
                }
                for action in snap['actions']
            ],
        }

        # ───────────── Bước 3 (server C: nhịp chạy, trần 0): dựng lại mà không gọi thêm ─────────────
        calls_before = counts['total']
        events_before = len(ledger['events'])
        actions_before = len(snap['actions'])
        reviews_before = len(rows)
        rep['steps']['start_C_s'] = round(server.start('C', False, no_calls, store_calls()), 1)
        time.sleep(RESTART_WAIT_S)
        ledger_after, problem_after = read_ledger(ledger_file)
        snap_after = snapshot(goal_id)
        new_events = (ledger_after or {}).get('events', [])[events_before:]
        rep['restart'] = {
            'new_ledger_events': new_events,
            'ledger_status': problem_after or 'verified',
            'actions': len(snap_after['actions']) - actions_before,
            'reviews': len(snap_after['reviews']) - reviews_before,
        }
        rep['restart']['ok'] = check(
            'dựng lại: không lượt nào được gọi hay thử gọi thêm (sổ, hành động, hàng review không đổi)',
            ledger_after is not None
            and len(ledger_after['calls']) == calls_before
            and not new_events
            and len(snap_after['actions']) == actions_before
            and len(snap_after['reviews']) == reviews_before,
        )
        if snap_after['goal']['status'] == 'active':
            pause = {'command': 'pause', 'expected_revision': snap_after['goal']['revision']}
            status_code, _ = api('POST', commands, json=pause)
            check(
                'kết thúc: tạm dừng mục tiêu còn mở qua API, không còn việc nền', status_code == 200
            )
        rep['final'] = {'status': snapshot(goal_id)['goal']}
        if scen == 'ledger_lost_end':
            # Ca dry: sổ biến mất ngay trước lần đọc cuối (đổi tên, không xoá).
            os.replace(ledger_file, ledger_file.with_name(ledger_file.name + '.lost'))
    except SystemExit as exc:
        print(f'DỪNG: {exc}')
        rep['stopped'] = str(exc)
    except Exception as exc:  # noqa: BLE001
        check(f'bộ chạy không lỗi ({type(exc).__name__}: {exc})', False)
    finally:
        server.kill()
        # Lần đọc sổ cuối cùng mới là căn cứ: thiếu, hỏng hay lệch là chưa xác minh, không bao giờ là 0 lượt.
        ledger, problem = read_ledger(ledger_file)
        rep['ledger'] = ledger
        rep['ledger_status'] = problem or 'verified'
        final_counts = PL.ledger_counts(ledger) if ledger else None
        rep['ledger_final_counts'] = final_counts
        counted = final_counts['total'] if final_counts else None
        rep['model_turns'] = {
            'chat': 0,
            'background_real': counted if MODE == 'real' else 0,
            'background_simulated': counted if MODE == 'dry' else 0,
        }
        # Hai sổ lượt engine của server sandbox (usage.json và từng dòng) phải đọc được và khớp nhau ở cả hai chế độ; ở
        # dry còn phải bằng 0.
        try:
            usage = json.loads((state / 'usage.json').read_text(encoding='utf-8'))
            totals = usage.get('total') if isinstance(usage, dict) else None
            if not isinstance(totals, dict) or not all(
                isinstance(entry, dict)
                and 'turns' in entry
                and type(entry['turns']) is int
                and entry['turns'] >= 0
                for entry in totals.values()
            ):
                raise ValueError('usage.json sai cấu trúc')
            turns = sum(entry['turns'] for entry in totals.values())
            event_lines = [
                line
                for line in (state / 'usage-events.jsonl').read_text(encoding='utf-8').splitlines()
                if line.strip()
            ]
            if len(event_lines) != turns:
                raise ValueError(f'hai sổ lệch nhau: {turns} lượt, {len(event_lines)} dòng')
            rep['engine_turns_logged'] = turns
            rep['engine_turns_status'] = 'verified'
        except (OSError, ValueError) as exc:
            rep['engine_turns_logged'] = None
            rep['engine_turns_status'] = f'unverified: {type(exc).__name__}: {str(exc)[:120]}'
        if MODE == 'dry':
            check(
                f"dry: đã xác minh server không ghi lượt engine thật nào ({rep['engine_turns_status']})",
                rep['engine_turns_logged'] == 0,
            )
        # Giữ bằng chứng sau khi mọi server đã dừng: kho, log đã che khoá, sổ usage và brain tạm được chép vào một thư mục
        # mới trong hồ sơ. Kho là bắt buộc khi đã có mục tiêu; log của mọi server đã dựng cũng bắt buộc.
        required = ['resonance.sqlite3'] if rep.get('goal_id') else []
        required += [f"server-{item['n']}-{item['phase']}.log" for item in server.started]
        save_fault = (lambda name: name == 'resonance.sqlite3') if scen == 'save_error' else None
        try:
            kept_copy = PL.preserve_sandbox(base, out_dir, required=required, fault=save_fault)
        except Exception as exc:  # noqa: BLE001
            kept_copy = {
                'ok': False,
                'dest': '',
                'items': [],
                'error': f'{type(exc).__name__}: {str(exc)[:200]}',
            }
        rep['preserve'] = {
            'ok': kept_copy['ok'],
            'items': kept_copy['items'],
            'error': kept_copy.get('error', ''),
            'dest': Path(kept_copy['dest']).name if kept_copy.get('dest') else '',
        }
        rep['servers'] = server.started
        rep['seconds_total'] = round(time.time() - t_start, 1)
        rep['checks'] = log
        acceptance, reason = PL.decide_acceptance(rep, fails, MODE)
        rep['acceptance'] = acceptance
        rep['acceptance_why'] = reason
        try:
            rep['commit'] = subprocess.run(
                ['git', 'rev-parse', 'HEAD'],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                timeout=10,
            ).stdout.strip()
        except Exception:  # noqa: BLE001
            rep['commit'] = ''
        delete = PL.may_delete_sandbox(MODE, acceptance, kept_copy, base, out_dir)
        # Ghi hồ sơ cuối cũng là một phần của kết luận (review cổng vòng 2): file đường khôi phục ghi trước, báo cáo JSON
        # ghi sau cùng. Một lần ghi bắt buộc hỏng thì kết luận thành technical_failed và sandbox được giữ; dòng A5_PILOT,
        # mã thoát và báo cáo (nếu ghi được) luôn nói cùng một kết luận.
        delete = PL.finalize_record(
            rep,
            MODE,
            scen,
            base,
            out_dir,
            kept_copy,
            delete,
            final_counts,
            fault=PL.dry_fault(MODE, scen),
        )
        if delete:
            shutil.rmtree(base, ignore_errors=True)
    return PL.EXIT_CODES.get(rep['acceptance'], 1)


# ───────────── dry: mỗi ca một tiến trình con; real: chỉ đúng ca chính ─────────────

DRY_CASES = {
    # ca: (biến môi trường thêm, kết luận, nhánh, (lượt làm, lượt review) trong sổ cuối, câu phải có trong output)
    # Kỹ thuật đạt và mục tiêu đã chốt: chờ duyệt nội dung.
    'main_pass': ({}, 'pending_content_review', 'pass_first', (1, 1), 'chốt đạt sau review pass'),
    'main_fix': (
        {},
        'pending_content_review',
        'one_fix_then_pass',
        (2, 2),
        'vai làm có lượt sửa riêng',
    ),
    # Kỹ thuật đạt nhưng nhánh nghiệp vụ chưa xong (các nhánh đã định nghĩa sẵn).
    'fix_cap': (
        {},
        'business_incomplete',
        'pilot_cap_after_two_reviews',
        (2, 2),
        'dựng lại: không lượt nào',
    ),
    'ledger_cap': (
        {},
        'business_incomplete',
        'pilot_cap_after_two_reviews',
        (2, 2),
        'ok   sổ pilot chặn lượt sửa thứ ba',
    ),
    'review_unknown': (
        {},
        'business_incomplete',
        'review_unknown',
        (1, 1),
        'dựng lại: không lượt nào',
    ),
    'maker_not_met': (
        {},
        'business_incomplete',
        'maker_not_met',
        (1, 0),
        'dựng lại: không lượt nào',
    ),
    # Lỗi kỹ thuật đi qua đường điều phối thật (engine giả): technical_failed, giữ nhánh, giữ sandbox.
    'maker_error': ({}, 'technical_failed', 'maker_error', (1, 0), 'A5_PILOT_KEPT'),
    'reviewer_error': ({}, 'technical_failed', 'reviewer_error', (1, 1), 'A5_PILOT_KEPT'),
    'final_is_error': ({}, 'technical_failed', 'maker_error', (1, 0), 'A5_PILOT_KEPT'),
    'timeout': ({}, 'technical_failed', 'maker_error', (1, 0), 'A5_PILOT_KEPT'),
    'missing_output': ({}, 'technical_failed', 'pass_first', (1, 1), 'FAIL đầu ra mọi lượt làm'),
    'ledger_lost_end': ({}, 'technical_failed', 'pass_first', (None, None), 'A5_PILOT_KEPT'),
    'save_error': ({}, 'technical_failed', 'pass_first', (1, 1), 'A5_PILOT_KEPT'),
    'early_crash': ({}, 'technical_failed', None, (0, 0), 'FAIL bộ chạy không lỗi'),
    'ledger_corrupt': ({}, 'technical_failed', None, (None, None), 'FAIL sổ lượt pilot đọc được'),
    # Ghi hồ sơ cuối bị lỗi (review cổng vòng 2), đi qua run_case thật: dù kết quả đạt, nghiệp vụ chưa xong hay vốn đã lỗi
    # kỹ thuật, đều thành technical_failed, mã thoát 1, sandbox được giữ, nhánh giữ nguyên.
    'report_fault': ({}, 'technical_failed', 'pass_first', (1, 1), 'KHÔNG GHI ĐƯỢC HỒ SƠ CUỐI'),
    'recovery_fault': (
        {},
        'technical_failed',
        'review_unknown',
        (1, 1),
        'KHÔNG GHI ĐƯỢC HỒ SƠ CUỐI',
    ),
    'report_fault_technical': (
        {},
        'technical_failed',
        'maker_error',
        (1, 0),
        'KHÔNG GHI ĐƯỢC HỒ SƠ CUỐI',
    ),
    # Bẫy: sổ giữ chỗ trước khi dựng (cho chắc) nên có một dòng `not_built`; không có lời gọi nào tới engine.
    'tripwire': ({}, 'technical_failed', None, (1, 0), 'FAIL dry: không chạm bẫy'),
    # Dừng ở cổng, trước khi có server nào gọi được model.
    'cost': (
        {'NAOTA_RESONANCE_A5_MAX_CALLS': '3'},
        'stopped',
        None,
        None,
        'dừng trước mọi lượt: hạn mức',
    ),
    'auth': ({}, 'stopped', None, None, 'dừng trước mọi lượt: không chứng minh'),
    'ledger_exists': ({}, 'stopped', None, None, 'sổ lượt pilot đã có từ lần chạy trước'),
    'precondition': ({}, 'stopped', None, None, 'kiểm bắt buộc hỏng: tiền điều kiện'),
    'sha_mismatch': (
        {'NAOTA_RESONANCE_A5_APPROVED_SHA': '0' * 40},
        'stopped',
        None,
        None,
        'dừng trước mọi lượt: nguồn',
    ),
}
# Bước giữ bằng chứng phải đạt ở mọi ca, trừ ca cố ý chèn lỗi lúc lưu.
PRESERVE_FAILS = {'save_error'}
# Các ca sự cố mà sandbox phải được giữ lại kèm đường khôi phục.
KEEPS_SANDBOX = (
    'save_error',
    'maker_error',
    'timeout',
    'early_crash',
    'ledger_corrupt',
    'ledger_lost_end',
    'report_fault',
    'recovery_fault',
    'report_fault_technical',
)
# Các ca dừng ở cổng, chưa có gì để chép làm bằng chứng.
STOPPED_AT_GATE = ('cost', 'auth', 'ledger_exists', 'sha_mismatch')


def _incident_problems(name: str, case_dir: Path, kept: str) -> list:
    """Kiểm thêm cho các ca sự cố: nguồn còn nguyên, file hỏng không bị ghi đè, có đường khôi phục."""

    def is_file(path):
        return os.path.isfile(PL._xp(path))

    def is_dir(path):
        return os.path.isdir(PL._xp(path))

    problems = []
    if name == 'ledger_corrupt':
        with open(PL._xp(case_dir / 'a5-pilot-ledger.json'), 'rb') as fh:
            if fh.read() != '{hỏng'.encode('utf-8'):
                problems.append('sổ hỏng bị ghi đè')
    if name == 'ledger_lost_end' and not is_file(case_dir / 'a5-pilot-ledger.json.lost'):
        problems.append('sổ đổi tên không còn')
    if name in KEEPS_SANDBOX:
        if not kept or not is_dir(kept):
            problems.append('sandbox không được giữ')
        elif name != 'early_crash' and not is_file(Path(kept) / 'state' / 'resonance.sqlite3'):
            problems.append('kho gốc trong sandbox không còn')
        # Ca chặn chính file khôi phục thì đường sandbox phải hiện trên stdout/stderr (câu "KHÔNG GHI ĐƯỢC HỒ SƠ CUỐI").
        if name != 'recovery_fault' and not is_file(case_dir / 'a5-pilot-recovery.txt'):
            problems.append('thiếu đường khôi phục')
    if name not in PRESERVE_FAILS and name not in STOPPED_AT_GATE:
        copy_dir = case_dir / 'sandbox'
        logs = os.listdir(PL._xp(copy_dir / 'logs')) if is_dir(copy_dir / 'logs') else []
        if not any(entry.startswith('server-') for entry in logs):
            problems.append('bản sao bằng chứng thiếu log server')
        if name != 'early_crash' and not is_file(copy_dir / 'state' / 'resonance.sqlite3'):
            problems.append('bản sao bằng chứng thiếu kho')
    return problems


def _channel_problems(name: str, case_dir: Path, got: dict, kept: str, returncode: int) -> list:
    """Các kênh kết quả phải nói cùng một điều (review cổng vòng 2): mã thoát đúng hợp đồng của kết luận; báo cáo JSON
    phải có (trừ ca chèn lỗi ghi báo cáo, khi đó nó phải không có) và nói cùng kết luận, nhánh, trạng thái giữ sandbox với
    dòng A5_PILOT; dòng KEPT xuất hiện đúng khi sandbox được giữ."""
    problems = []
    want_exit = PL.EXIT_CODES.get(DRY_CASES[name][1], 1)
    if returncode != want_exit:
        problems.append(f'mã thoát {returncode}, hợp đồng {want_exit}')
    report_file = case_dir / f'a5-pilot-dry-{name}.json'
    if PL.dry_fault('dry', name) == 'report':
        if os.path.exists(PL._xp(report_file)) or got.get('report_saved') is not False:
            problems.append('ca lỗi ghi báo cáo mà vẫn có báo cáo hay report_saved khác false')
    elif not os.path.isfile(PL._xp(report_file)):
        problems.append('thiếu báo cáo JSON bắt buộc')
    else:
        with open(PL._xp(report_file), 'rb') as fh:
            saved = json.loads(fh.read().decode('utf-8'))
        fields = ('acceptance', 'branch', 'sandbox_kept')
        same = tuple(saved.get(f) for f in fields) == tuple(got.get(f) for f in fields)
        if not same or got.get('report_saved') is not True:
            problems.append('báo cáo JSON khác dòng A5_PILOT')
    if bool(kept) != bool(got.get('sandbox_kept')):
        problems.append('dòng KEPT không khớp sandbox_kept')
    return problems


def _parse_summary(line: str) -> tuple:
    """Tách dòng `A5_PILOT <json> PRESERVE <json> LEDGER <json>` thành (tóm tắt, bảo toàn, số lượt trong sổ)."""
    head, _sep, rest = line[len('A5_PILOT ') :].partition(' PRESERVE ')
    preserved, _sep, tail = rest.partition(' LEDGER ')
    return json.loads(head), json.loads(preserved or 'null'), json.loads(tail or 'null')


if SCEN:
    sys.exit(run_case(SCEN))
if MODE == 'real':
    sys.exit(run_case('main'))

only = [case for case in os.environ.get('NAOTA_RESONANCE_A5_DRY_ONLY', '').split(',') if case]
dry_dir = Path(os.environ.get('NAOTA_RESONANCE_A5_DRY_DIR') or tempfile.mkdtemp(prefix='rsa5dry-'))
os.environ['NAOTA_RESONANCE_A5_DRY_DIR'] = str(dry_dir)
bad = []
for name, (extra, want, want_branch, want_calls, needle) in DRY_CASES.items():
    if only and name not in only:
        continue
    case_dir = dry_dir / name
    if case_dir.exists():
        print(f'FAIL ca {name}: thư mục hồ sơ đã có ({case_dir}); không ghi đè')
        bad.append(name)
        continue
    case_env = {
        **os.environ,
        'NAOTA_RESONANCE_A5_SCENARIO': name,
        'PYTHONIOENCODING': 'utf-8',
        **extra,
    }
    case_env.pop('NAOTA_RESONANCE_A5_OUT', None)
    if 'NAOTA_RESONANCE_A5_APPROVED_SHA' not in extra:
        case_env.pop('NAOTA_RESONANCE_A5_APPROVED_SHA', None)
    proc = subprocess.run(
        [sys.executable, str(HERE)],
        cwd=str(ROOT),
        env=case_env,
        capture_output=True,
        text=True,
        encoding='utf-8',
        timeout=1800,
    )
    case_dir.mkdir(parents=True, exist_ok=True)
    (case_dir / f'a5-pilot-dry-{name}.txt').write_text(
        proc.stdout + proc.stderr[-4000:], encoding='utf-8', newline='\n'
    )
    out_lines = proc.stdout.splitlines()
    summary_line = next((line for line in out_lines if line.startswith('A5_PILOT ')), '')
    kept = next(
        (
            line[len('A5_PILOT_KEPT ') :].strip()
            for line in out_lines
            if line.startswith('A5_PILOT_KEPT ')
        ),
        '',
    )
    got, preserved_ok, ledger_seen = {}, None, None
    if summary_line:
        got, preserved_ok, ledger_seen = _parse_summary(summary_line)
    calls = (ledger_seen['maker'], ledger_seen['reviewer']) if ledger_seen else (None, None)
    if summary_line:
        problems = _incident_problems(name, case_dir, kept)
    else:
        problems = ['không có dòng A5_PILOT']
    problems += _channel_problems(name, case_dir, got, kept, proc.returncode)
    real_turns = (got.get('model_turns') or {}).get('background_real', 1)
    passed = (
        got.get('acceptance') == want
        and needle in proc.stdout
        and got.get('engine_turns_logged') == 0
        and real_turns == 0
        and (want_branch is None or got.get('branch') == want_branch)
        and (want_calls is None or calls == want_calls)
        and preserved_ok is (name not in PRESERVE_FAILS)
        and not problems
    )
    print(
        ('ok   ' if passed else 'FAIL ')
        + f"ca {name}: kết luận {got.get('acceptance')} (mong {want}), nhánh "
        f"{got.get('branch')} (mong {want_branch}), sổ (làm, review) {calls} (mong {want_calls}), bảo toàn "
        f"{preserved_ok}, sandbox giữ {bool(kept)}, lượt engine server ghi {got.get('engine_turns_logged')}"
        + (f', lỗi: {problems}' if problems else '')
    )
    if not passed:
        bad.append(name)
        print('\n'.join('    ' + line for line in out_lines[-30:]))
    elif (
        kept
        and preserved_ok
        and Path(kept).is_dir()
        and not Path(kept).resolve().is_relative_to(case_dir.resolve())
    ):
        # Ca ra đúng kỳ vọng và bằng chứng đã chép đủ vào hồ sơ của ca: dọn bản sandbox trùng. Ca bảo toàn lỗi thì giữ.
        shutil.rmtree(kept, ignore_errors=True)
    if got.get('engine_turns_logged') != 0 or real_turns != 0:
        print(
            f"DỪNG CẢ ĐỢT: ca {name} có lượt engine {got.get('engine_turns_logged')!r} "
            f"({got.get('engine_turns_status') or 'không có báo cáo'}); không mở ca kế tiếp, không thử lại."
        )
        if name not in bad:
            bad.append(name)
        break
print(f'\nhồ sơ dry: {dry_dir}')
if bad:
    print(f'\n{len(bad)} FAIL:', bad)
    sys.exit(1)
print('\nOK')
