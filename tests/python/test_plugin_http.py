"""HTTP routes for plugins: `ctx.register_http` and `ctx.register_well_known`.

    python tests/run.py plugin_http      (KHÔNG mạng)

Viết ra khi "Naota trong ChatGPT" được tách khỏi lõi thành một gói trong kho. Vì thế file này
giữ các ranh giới mà lõi phải canh thay cho mọi gói, kể cả gói viết cẩu thả:

1. Mặc định mỗi đường đòi đăng nhập bằng TRÌNH DUYỆT (cookie); token API không mở được.
2. Có `public=True` thì ai cũng vào được, nhưng chỉ với đúng method đã khai báo.
3. `no_cookie=True` được bỏ qua CSRF, và lõi XOÁ cookie trước khi chuyển cho plugin. Bỏ CSRF
   mà vẫn để cookie thì trang lạ mượn được phiên của chủ.
4. `/.well-known/<tên>` mở công khai, không cookie, chỉ nhận GET.
5. Plugin nằm trong BRAIN không được mở đường nào, vì model ghi được vào brain.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-plughttp-')
os.environ['NAOTA_REQUIRE_LOGIN'] = '1'
os.environ['NAOTA_ENABLE_USER_PLUGINS'] = 'true'

from fastapi.testclient import TestClient  # noqa: E402
import config as cfg  # noqa: E402
import main  # noqa: E402
import plugins_host  # noqa: E402

failures = []


def check(label, passed, detail=''):
    suffix = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failures.append(label)


def install_plugin(parent: Path, slug: str, code: str, extra_yaml: str = ''):
    folder = parent / slug
    folder.mkdir(parents=True, exist_ok=True)
    manifest = f'name: {slug}\nslug: {slug}\nenabled: true\nmin_mode: readonly\n{extra_yaml}'
    (folder / 'plugin.yaml').write_text(manifest, encoding='utf-8')
    (folder / 'plugin.py').write_text(code, encoding='utf-8')


GLOBAL_PLUGIN = """
from starlette.responses import PlainTextResponse


def settings_page(request, context):
    return '<h1>trang cai dat</h1>'


def public_status(request, context):
    return {'ok': True, 'slug': context.slug}


def owner_write(request, context):
    return {'ghi': True}


async def webhook(request, context):
    raw = await request.body()
    return {'cookie': request.headers.get('cookie', ''), 'body': raw.decode()}


def crash(request, context):
    return 1 / 0


def meta(request, context):
    return PlainTextResponse('meta:' + request.url.path)


def register(ctx):
    ctx.register_http('', settings_page)
    ctx.register_http('status', public_status, public=True)
    ctx.register_http('status', owner_write, methods=('POST',))
    ctx.register_http('hook', webhook, methods=('POST',), public=True, no_cookie=True)
    ctx.register_http('loi', crash, public=True)
    ctx.register_well_known('demo-meta', meta)
"""

VAULT_PLUGIN = """
def register(ctx):
    ctx.register_http('x', lambda request, context: {'lot': True}, public=True)
    ctx.register_well_known('vault-meta', lambda request, context: {'lot': True})
"""

install_plugin(plugins_host.GLOBAL_DIR, 'demo-http', GLOBAL_PLUGIN, 'page: ""\n')
vault = Path(tempfile.mkdtemp(prefix='naota-plughttp-vault-'))
install_plugin(vault / 'plugins', 'vault-http', VAULT_PLUGIN)
plugins_host.invalidate()

settings = cfg.read_settings()
password_hash, salt = cfg.hash_password('matkhau123')
settings['auth'] = {'username': 'admin', 'password_hash': password_hash, 'salt': salt}
cfg.write_settings(settings)

# One client is a stranger with no cookie; the other is the owner, signed in through the browser.
stranger = TestClient(main.app)
owner = TestClient(main.app)
login = owner.post('/auth/login', data={'username': 'admin', 'password': 'matkhau123'})
check('chủ đăng nhập thành công', login.status_code == 200 and login.json().get('ok'))

SAME_ORIGIN = {'Origin': 'http://testserver'}
FOREIGN_ORIGIN = {'Origin': 'https://trang-la.example'}


def status_of(client, method, path, **options):
    return getattr(client, method)(path, **options).status_code


# ---- 1. mặc định phải đăng nhập ---------------------------------------------------------
check(
    'người lạ mở trang cài đặt của plugin bị 401',
    status_of(stranger, 'get', '/ext/demo-http/') == 401,
)
page = owner.get('/ext/demo-http/')
check(
    'chủ mở được trang cài đặt, chuỗi trả về được gửi dạng HTML',
    page.status_code == 200
    and 'trang cai dat' in page.text
    and page.headers['content-type'].startswith('text/html'),
)
check(
    '/ext/<slug> thiếu gạch cuối vẫn tới trang gốc',
    status_of(owner, 'get', '/ext/demo-http') == 200,
)

# ---- 2. công khai theo từng method -----------------------------------------------------
public = stranger.get('/ext/demo-http/status')
check(
    'GET công khai: người lạ vào được, dict ra JSON',
    public.status_code == 200 and public.json() == {'ok': True, 'slug': 'demo-http'},
)
check(
    'POST cùng đường mà KHÔNG công khai thì người lạ bị chặn',
    status_of(stranger, 'post', '/ext/demo-http/status') == 401,
)
written = owner.post('/ext/demo-http/status', headers=SAME_ORIGIN)
check(
    'chủ POST được vào đường không công khai',
    written.status_code == 200 and written.json() == {'ghi': True},
    written.text,
)
check(
    'method chưa khai báo trả 404',
    status_of(owner, 'delete', '/ext/demo-http/status', headers=SAME_ORIGIN) == 404,
)
check(
    'đường không có trả 404 (khi đã đăng nhập)',
    status_of(owner, 'get', '/ext/demo-http/khong-co') == 404,
)
check(
    'plugin không có, người lạ gọi: 401 (không dò ra được plugin nào đang cài)',
    status_of(stranger, 'get', '/ext/khong-co/x') == 401,
)

# ---- 3. no_cookie: bỏ CSRF và xoá cookie ------------------------------------------------
hook = owner.post('/ext/demo-http/hook', content=b'ping', headers=FOREIGN_ORIGIN)
check(
    'no_cookie: Origin lạ vẫn đi qua (máy chủ bên ngoài gọi vào)',
    hook.status_code == 200,
    hook.text,
)
check(
    'no_cookie: plugin KHÔNG nhận được cookie phiên của chủ',
    hook.json().get('cookie') == '',
    hook.text,
)
check('no_cookie: thân request tới plugin còn nguyên', hook.json().get('body') == 'ping')
blocked = owner.post('/ext/demo-http/status', headers=FOREIGN_ORIGIN)
check(
    'đường KHÔNG có no_cookie: Origin lạ bị CSRF chặn',
    blocked.status_code == 403,
    blocked.status_code,
)

# ---- plugin ném lỗi -------------------------------------------------------------------
crashed = stranger.get('/ext/demo-http/loi')
check(
    'plugin ném lỗi thì trả 500 gọn, không lộ traceback',
    crashed.status_code == 500 and 'Traceback' not in crashed.text,
)

# ---- 4. well-known --------------------------------------------------------------------
meta = stranger.get('/.well-known/demo-meta')
check(
    'well-known: người lạ đọc được',
    meta.status_code == 200 and meta.text == 'meta:/.well-known/demo-meta',
)
tail = stranger.get('/.well-known/demo-meta/con/duong')
check(
    'well-known: phần đuôi sau tên vẫn về cùng plugin',
    tail.status_code == 200 and tail.text.endswith('/con/duong'),
)
check(
    'well-known chưa ai khai thì không công khai',
    status_of(stranger, 'get', '/.well-known/khong-co') == 401,
)
check(
    'well-known chỉ nhận GET',
    status_of(stranger, 'post', '/.well-known/demo-meta') in (401, 405),
)

# ---- 5. plugin trong brain không có đường nào ------------------------------------------
check(
    'plugin trong brain không mở được /ext',
    status_of(stranger, 'get', '/ext/vault-http/x') == 401
    and status_of(owner, 'get', '/ext/vault-http/x') == 404,
)
check(
    'plugin trong brain không giành được well-known',
    status_of(stranger, 'get', '/.well-known/vault-meta') == 401,
)

# ---- nút "Mở trang" -------------------------------------------------------------------
described = {entry['slug']: entry for entry in plugins_host.describe(None)}
check(
    'describe trả về trang của plugin có khai page',
    described['demo-http'].get('page') == '/ext/demo-http/',
)

# ---- kiểm tham số của register_http --------------------------------------------------------
context = plugins_host.PluginContext('x', 'user', Path('.'), None)
BAD_ROUTES = (
    dict(path='../a'),
    dict(path='a//b'),
    dict(path='a', methods=('TRACE',)),
    dict(path='a', no_cookie=True),
)


def refuses(register, *args, **options):
    try:
        register(*args, **options)
    except ValueError:
        return True
    return False


for bad in BAD_ROUTES:
    check(
        f'register_http từ chối {bad}',
        refuses(context.register_http, handler=lambda request, ctx: '', **bad),
    )
check(
    'register_well_known từ chối tên có ../',
    refuses(context.register_well_known, '../x', lambda request, ctx: ''),
)

print()
if failures:
    print(f'ĐỎ {len(failures)} ca')
    raise SystemExit(1)
print('xanh hết')
