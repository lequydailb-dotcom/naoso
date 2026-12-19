"""Model riêng của Naota Core, và đèn báo đăng nhập không còn báo nhầm.

    python tests/run.py core_model_bao_sai

Trước đây Naota Core không có chỗ chọn model, còn nhiều thông báo "mất đăng nhập" vẫn bật dù
đã đăng nhập. Đặc tả: naota-core-chi-huy-thong-bao, mục 1 và 2. Không dùng mạng hay model.

- Chat của Core chạy theo ghim của Core (`model.core_provider/core_model`); chưa ghim thì theo
  model chính; ghim riêng của từng chat bị bỏ qua. Chọn model ở thanh model của chat Core là ghim
  cho cả Core, chọn "Theo model chính" thì gỡ ghim. Lượt đầu của chat Core không bị đóng dấu
  model, và meta của chat trả đúng ghim của Core.
- Đèn não chỉ soi lỗi đăng nhập ở lượt lỗi hoặc kết quả ngắn một dòng. Cờ "đã báo" còn nguyên
  sau khi khởi động lại.
- Kiểm tra sau khởi động không coi kết nối đang tải lần đầu là hỏng.
- Bàn sự cố gom các lần hỏng sau vào sự cố đang ở trạng thái "cần bạn", không báo lại.
- Khi Zalo bị giành phiên, mốc giờ đã báo được ghi xuống kho.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-core-model-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

failed = []


def check(label, passed, detail=''):
    prefix = 'ok   ' if passed else 'FAIL '
    suffix = f'  [{str(detail)[:300]}]' if detail and not passed else ''
    print(prefix + label + suffix)
    if not passed:
        failed.append(label)


import config as cfgmod  # noqa: E402
import connect_health as CH  # noqa: E402
import incident_desk as ID  # noqa: E402
import naota_core  # noqa: E402
import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

if os.environ['NAOTA_STATE_DIR'] not in str(cfgmod.STATE_DIR):
    print(f'FAIL state dir is not the temp dir: {cfgmod.STATE_DIR}. STOP.')
    sys.exit(1)

# ---- 1. Model của Naota Core ----
cfgmod.update_settings(
    {
        'model': {
            'main': {'provider': 'anthropic-cli', 'model': 'opus'},
            'groq_api_key': 'gsk_test',
            'core_provider': '',
            'core_model': '',
        }
    }
)
sessions = main.get_store()
core_chat = sessions.create_session(brain='brain', channel=naota_core.CHANNEL)
plain_chat = sessions.create_session(brain='brain')
# a stamp left on this one Core chat from its first turn
sessions.set_pinned_model(core_chat, 'groq', 'old-stamp')


def model_settings():
    return cfgmod.read_settings().get('model', {})


def resolve(session_id):
    """(provider, model) the chat would run on right now."""
    provider, _, _, model = main._chat_provider_for_session(
        model_settings(), sessions.get_session(session_id)
    )
    return provider, model


check(
    'a Core chat with no Core pin follows the main model, its own old stamp is ignored',
    resolve(core_chat) == ('anthropic-cli', 'opus'),
    resolve(core_chat),
)

http = TestClient(main.app, base_url='http://127.0.0.1:8080')
reply = http.post(f'/sessions/{core_chat}/model', data={'provider': 'groq', 'model': 'qwen3-32b'})
check(
    'picking a model in a Core chat pins Naota Core as a whole',
    reply.status_code == 200
    and reply.json().get('scope') == 'core'
    and model_settings().get('core_provider') == 'groq'
    and model_settings().get('core_model') == 'qwen3-32b',
    reply.text,
)
check(
    "...and clears the chat's own old stamp",
    not (sessions.get_session(core_chat) or {}).get('pinned_provider'),
)
second_core_chat = sessions.create_session(brain='brain', channel=naota_core.CHANNEL)
full_route = main._chat_provider_for_session(
    model_settings(), sessions.get_session(second_core_chat)
)
check(
    'a new Core chat runs on the Core pin',
    full_route == ('groq', 'api', 'gsk_test', 'qwen3-32b'),
    full_route,
)
check(
    'an ordinary chat is not touched by the Core pin',
    resolve(plain_chat) == ('anthropic-cli', 'opus'),
    resolve(plain_chat),
)
core_meta = http.get(f'/sessions/{second_core_chat}/meta').json()
check(
    'meta of a Core chat shows the Core pin',
    core_meta.get('pinned_provider') == 'groq'
    and core_meta.get('pinned_model') == 'qwen3-32b'
    and core_meta.get('pin_ok') is True
    and core_meta.get('agent_slug') == naota_core.SLUG,
    core_meta,
)
cfgmod.update_settings({'model': {'main': {'provider': 'anthropic-cli', 'model': 'sonnet'}}})
check(
    'changing the main model does not move a pinned Core',
    resolve(second_core_chat) == ('groq', 'qwen3-32b'),
    resolve(second_core_chat),
)
reply = http.post(f'/sessions/{second_core_chat}/model', data={'provider': '', 'model': ''})
check(
    "'Follow the main model' clears the Core pin",
    reply.status_code == 200
    and not model_settings().get('core_provider')
    and not model_settings().get('core_model'),
    model_settings(),
)
check(
    'then every Core chat follows the main model again, live',
    resolve(core_chat) == ('anthropic-cli', 'sonnet'),
    resolve(core_chat),
)
core_meta = http.get(f'/sessions/{core_chat}/meta').json()
check(
    'meta of a Core chat following the main model shows no pin',
    not core_meta.get('pinned_provider'),
    core_meta,
)
cfgmod.update_settings({'model': {'core_provider': 'openrouter', 'core_model': 'x/y'}})
check(
    'a broken Core pin (no key) falls back to the main model',
    resolve(core_chat)[0] == 'anthropic-cli',
    resolve(core_chat)[0],
)
cfgmod.update_settings({'model': {'core_provider': '', 'core_model': ''}})
reply = http.post(f'/sessions/{plain_chat}/model', data={'provider': 'groq', 'model': 'm1'})
check(
    'an ordinary chat still pins only itself',
    reply.json().get('scope') is None
    and (sessions.get_session(plain_chat) or {}).get('pinned_provider') == 'groq'
    and not model_settings().get('core_provider'),
    reply.text,
)

main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
# a first-turn stamp on a Core chat is harmless, the resolver ignores it
sessions.set_pinned_model(second_core_chat, 'groq', 'qwen3-32b')
check(
    'a first-turn stamp left on a Core chat does not pin it',
    resolve(second_core_chat) == ('anthropic-cli', 'sonnet'),
    resolve(second_core_chat),
)
picker_js = (ROOT / 'dashboard' / 'model-picker.js').read_text(encoding='utf-8')
check(
    "model bar: a Core chat's pin says it is for every Core chat",
    "'mpick.core_pin_title'" in picker_js,
)

# ---- 2. Đèn não: không soi chữ trong câu trả lời bình thường ----
check(
    'a long answer is not an error line',
    not CH.looks_like_error_line('Đây là câu trả lời dài. ' * 20 + 'not logged in'),
)
check(
    'a short sign-in error is an error line',
    CH.looks_like_error_line('Invalid API key · Please run /login'),
)
check('an empty result is not an error line', not CH.looks_like_error_line(''))
check(
    'a long answer quoting a sign-in phrase does not light the engine light',
    not CH.flag_engine_auth_error('claude', 'Câu trả lời bình thường. ' * 20 + 'Please run /login')
    and CH._engines.get('claude') is None,
)

engine_alerts = []


async def record_engine_alert(text):
    engine_alerts.append(text)


CH.on_engine_down = record_engine_alert
CH.engines_in_use = lambda: {'claude'}


async def flag_expired_session():
    CH.flag_engine_auth_error('claude', 'Failed to authenticate: OAuth session expired')
    await asyncio.sleep(0)


asyncio.run(flag_expired_session())
check('a real sign-in failure is told once', len(engine_alerts) == 1, engine_alerts)
CH._engines.clear()  # a restart forgets everything held in memory
asyncio.run(flag_expired_session())
check(
    'after a restart the same failure is not told again (saved on disk)',
    len(engine_alerts) == 1,
    engine_alerts,
)
CH.engine_run_ok('claude')
check('a recovery clears the saved notice', not CH._engine_notified_saved().get('claude'))
CH._engines.clear()
asyncio.run(flag_expired_session())
check('the next failure after a recovery is told again', len(engine_alerts) == 2, engine_alerts)

# ---- 3. Kiểm tra sau khởi động: "đang khởi động" không phải hỏng ----


class IdlePool:
    def is_starting(self, spec):
        return False

    def init_error(self, spec):
        return ''


async def fake_check_one(conn, pool=None):
    kind = 'starting' if conn['id'] == 'dang-tai' else 'auth'
    return {'ok': False, 'kind': kind, 'message': 'x'}


CH.check_one = fake_check_one
CH.mcp_store.resolved = lambda *_a, **_k: [
    {'id': 'dang-tai', 'label': 'A'},
    {'id': 'hong', 'label': 'B'},
]
CH.mcp_client.co_server_de_dial = lambda c: True
CH.mcp_client._conn_spec = lambda c: {'key': c['id']}
connection_alerts = []


async def record_connection_alert(text):
    connection_alerts.append(text)


CH.on_connections_down = record_connection_alert
smoke_result = asyncio.run(CH.startup_smoke('0.402.0', pool=IdlePool(), retry_after=0))
check(
    'a source still in its first download is not reported as broken',
    [entry['id'] for entry in smoke_result.get('failed') or []] == ['hong']
    and len(connection_alerts) == 1
    and 'B:' in connection_alerts[0]
    and 'A:' not in connection_alerts[0],
    (smoke_result, connection_alerts),
)

# ---- 4. Bàn sự cố: sự cố "cần bạn" không báo lại mỗi lần hỏng ----
desk_posts = []


async def record_desk_post(brain, text):
    desk_posts.append(text)


async def always_ask_person(prompt):
    return '{"action": "person", "message": "Cần đăng nhập lại."}'


desk = ID.IncidentDesk(
    ID.IncidentDeps(
        state_dir=lambda: Path(os.environ['NAOTA_STATE_DIR']),
        ask=always_ask_person,
        post=record_desk_post,
        retry={},
    )
)


async def fail_same_job_three_times():
    for _ in range(3):
        desk.report(
            'loop', 'kiem-tra-don', brain='brain', title='Kiểm tra đơn', error='not logged in'
        )
        await desk.wait_idle()


asyncio.run(fail_same_job_three_times())
incidents = desk.list() if hasattr(desk, 'list') else desk._load()
check(
    'three failures of the same job: one incident, one notice, counted 3 times',
    len(desk_posts) == 1
    and len(incidents) == 1
    and int(incidents[0].get('count') or 0) == 3
    and incidents[0].get('status') == 'needs_you',
    (desk_posts, incidents),
)

# ---- 5. Zalo bị giành phiên: mốc giờ báo nằm trong kho ----
zalo_source = (SERVER / 'zalo_personal_channel.py').read_text(encoding='utf-8')
check(
    'the eviction notice time is kept in the inbox store, read back after a restart',
    "store_key = f'zalo_thrash_bell:{account}'" in zalo_source
    and 'conversations.ghi_trang_thai(store_key, ' in zalo_source
    and "_remembered_time(state, 'tranh_phien_bao', store_key" in zalo_source
    and "conversations.doc_trang_thai(store_key, '0')" in zalo_source,
)

DASHES = [chr(0x2014), chr(0x2013)]
this_file = Path(__file__).read_text(encoding='utf-8')
check('no em or en dash in this test', not any(dash in this_file for dash in DASHES))

print()
if failed:
    raise SystemExit(f'FAIL {len(failed)}: ' + '; '.join(failed[:6]))
print('TẤT CẢ PASS')
