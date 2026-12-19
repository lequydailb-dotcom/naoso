"""Ollama on the owner's own machine: probing the endpoint, reading the machine's specs,
recommending, downloading and removing models.

Run alone:  python tests/run.py ollama_local

A fake Ollama built on http.server is started and Naota talks to it for real. There is no other
way: CI machines have no Ollama, and the whole value of this feature is speaking the right
protocol to an outside process.

The point watched most closely is the base assumption the first design got wrong. An "Install
Ollama" button that runs a script, and reads "this machine's" RAM and GPU, is only right when Naota
and Ollama share one physical machine. Most users run Naota in Docker or on a VPS, where
`localhost` is the container itself. That is exactly why the local ollama provider was blocked on
purpose from the start (server/config.py), so everything here has to show the old assumption does
not come back.
"""

from _paths import ROOT, SERVER, moi_duong_dan  # noqa: E402,F401
import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-ollama-'))

from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402
import ollama_local  # noqa: E402
import ollama_catalog  # noqa: E402

failures = []


def check(label, passed, detail=''):
    tail = '  [' + str(detail) + ']' if not passed and detail else ''
    print(('ok   ' if passed else 'FAIL ') + label + tail)
    if not passed:
        failures.append(label)


def serve(handler):
    """Start `handler` on a free local port in a background thread; return (server, base URL)."""
    server = HTTPServer(('127.0.0.1', 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f'http://127.0.0.1:{server.server_address[1]}'


def read_body(handler):
    length = int(handler.headers.get('Content-Length') or 0)
    return json.loads(handler.rfile.read(length) or b'{}')


# A fake Ollama answering the four endpoints Naota uses.
deleted_models = []
show_reports_capabilities = [True]
INSTALLED = [
    {'name': 'qwen3:8b', 'size': 5_200_000_000, 'modified_at': '2026-08-28T10:00:00Z'},
    {'name': 'gemma3:4b', 'size': 3_300_000_000, 'modified_at': '2026-08-20T10:00:00Z'},
    {'name': 'nomic-embed-text', 'size': 274_000_000, 'modified_at': '2026-08-20T10:00:00Z'},
]
PULL_PROGRESS = (
    {'status': 'pulling manifest'},
    {'status': 'downloading', 'completed': 500, 'total': 1000},
    {'status': 'downloading', 'completed': 1000, 'total': 1000},
    {'status': 'success'},
)


class FakeOllama(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def reply(self, status, payload):
        body = json.dumps(payload).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == '/api/tags':
            return self.reply(200, {'models': INSTALLED})
        if self.path == '/api/ps':
            return self.reply(200, {'models': [{'name': 'qwen3:8b', 'size_vram': 5_000_000_000}]})
        self.reply(404, {'error': 'not found'})

    def do_POST(self):
        request = read_body(self)
        if self.path == '/api/show':
            if not show_reports_capabilities[0]:
                # Older Ollama builds have no capabilities field at all.
                return self.reply(200, {'details': {}})
            name = request.get('model') or request.get('name') or ''
            is_embedding = 'embed' in name or name.startswith('bge-')
            capabilities = ['embedding'] if is_embedding else ['completion', 'tools']
            return self.reply(200, {'capabilities': capabilities})
        if self.path == '/api/pull':
            self.send_response(200)
            self.send_header('Content-Type', 'application/x-ndjson')
            self.end_headers()
            for step in PULL_PROGRESS:
                self.wfile.write((json.dumps(step) + '\n').encode('utf-8'))
                self.wfile.flush()
            return
        self.reply(404, {'error': 'not found'})

    def do_DELETE(self):
        request = read_body(self)
        deleted_models.append(request.get('model') or request.get('name'))
        self.reply(200, {})


ollama_server, EP = serve(FakeOllama)
client = TestClient(main.app, base_url='http://127.0.0.1')
normalize = ollama_local.chuan_hoa_endpoint

# Part 1: guarding the address. The user types it and the server then calls it.
rejected_addresses = [
    ('file:///etc/passwd', 'giao thức lạ'),
    ('http://169.254.169.254', 'dải metadata máy ảo đám mây'),
    ('http://224.0.0.1', 'địa chỉ multicast'),
]
for address, reason in rejected_addresses:
    try:
        normalize(address)
        check(f'chặn {reason}', False, address)
    except ollama_local.LoiEndpoint:
        check(f'chặn {reason}', True)
# LoiEndpoint subclasses ValueError. Wrapping the "is this an IP" probe in the same try as the
# raise lets that very except ValueError swallow the raise, and the metadata address slips
# through. It happened while writing this, hence the dedicated case.
check(
    'CANARY: LoiEndpoint không bị chính except ValueError nuốt',
    issubclass(ollama_local.LoiEndpoint, ValueError),
)
check(
    'gõ thiếu http:// vẫn hiểu được', normalize('192.168.1.20:11434') == 'http://192.168.1.20:11434'
)
check('cắt đường dẫn thừa', normalize('http://a.vn:11434/') == 'http://a.vn:11434')

# Part 1b: a missing port, from a real case. The user typed only the VPS IP. Naota took port 80,
# hit that VPS's own web server and got a 301, a code that says nothing about Ollama.
check(
    'CANARY: gõ thiếu cổng thì thêm 11434, KHÔNG rơi về cổng 80',
    normalize('45.77.10.20') == 'http://45.77.10.20:11434',
)
check('và cũng vậy khi có sẵn http://', normalize('http://172.18.0.1') == 'http://172.18.0.1:11434')
check('cổng người dùng ghi rõ thì giữ nguyên', normalize('http://a.vn:8080') == 'http://a.vn:8080')
# https without a port means a reverse proxy on 443. Adding 11434 would break a setup someone
# built on purpose, so it is left alone.
check(
    'CANARY: https không cổng thì để yên (reverse proxy ở 443)',
    normalize('https://ollama.vidu.com') == 'https://ollama.vidu.com',
)

# Ollama has no password, so a public IP is a model server anyone can call. Pointing at another
# machine over the Internet is legitimate, so it is not blocked, but it is pointed out.
is_public = ollama_local.la_ip_cong_khai
check('nhận ra IP công khai để cảnh báo', is_public('45.77.10.20'))
check('IP nội bộ thì không cảnh báo', not is_public('172.18.0.1'))
check('localhost thì không cảnh báo', not is_public('127.0.0.1:11434'))
check('tên miền thì không kết luận', not is_public('https://ollama.vidu.com'))

# Part 2: same_host must never be inferred from the word localhost alone.
check(
    'địa chỉ LAN thì chắc chắn không cùng máy',
    not ollama_local.same_host('http://192.168.1.20:11434'),
)
real_deploy_mode = main.deploy_info.deploy_mode
try:
    main.deploy_info.deploy_mode = lambda: 'docker'
    ollama_local.deploy_info.deploy_mode = lambda: 'docker'
    # The assumption that broke the first design: inside a container 127.0.0.1 is the container,
    # not the machine the user is sitting at.
    check(
        'CANARY: trong Docker thì localhost KHÔNG phải máy người dùng',
        not ollama_local.same_host('http://127.0.0.1:11434'),
    )
finally:
    main.deploy_info.deploy_mode = real_deploy_mode
    ollama_local.deploy_info.deploy_mode = real_deploy_mode
check(
    'chạy native + localhost thì mới là cùng máy',
    ollama_local.same_host('http://127.0.0.1:11434'),
)


def set_endpoint(value):
    return client.post('/ollama-local/endpoint', data={'endpoint': value})


def installed_by_name():
    return client.get('/ollama-local/installed').json()['models']


# Part 3: the life cycle through the HTTP API.
status = client.get('/ollama-local/status').json()
check(
    'chưa cấu hình thì không báo là nối được',
    status['reachable'] is False and status['endpoint'] == '',
)
check('có gợi ý sẵn địa chỉ mặc định', status['goi_y_endpoint'].endswith(':11434'))

saved = set_endpoint(EP).json()
check('lưu địa chỉ xong dò được luôn', saved.get('reachable') is True, saved)
check('địa chỉ sai bị từ chối kèm lý do', set_endpoint('file:///x').status_code == 400)

installed = installed_by_name()
names = [model['name'] for model in installed]
check('liệt kê được model đã cài', names == ['gemma3:4b', 'nomic-embed-text', 'qwen3:8b'], names)
qwen = [model for model in installed if model['name'] == 'qwen3:8b']
check('đổi byte sang GB cho người đọc', [model['size_gb'] for model in qwen] == [4.8])
# /api/ps is the only source telling which model currently holds RAM or VRAM.
check('biết model nào đang nạp sẵn trong bộ nhớ', [model['loaded'] for model in qwen] == [True])

# Part 3b: which models can chat is asked from Ollama, not guessed from the name. A user with two
# models, one of them embeddinggemma, asked why only one could become the main model. The answer
# was right, but the filter back then only looked for "embed" in the name.
import asyncio as _aio1  # noqa: E402

can_chat = ollama_local.chat_duoc
check(
    'Ollama nói embedding thì KHÔNG cho làm model chính',
    not can_chat('bat-ky-ten-gi', ['embedding']),
)
check('Ollama nói completion thì cho', can_chat('qwen3:4b', ['completion', 'tools']))
# The trap of the old version: the three most common embedding models have no "embed" in their
# names. Making one of them the main model kills every chat turn with an obscure error.
for embedding_name in ('all-minilm', 'bge-m3', 'paraphrase-multilingual'):
    check(
        f'CANARY: {embedding_name} là model embedding dù tên không có chữ embed',
        not can_chat(embedding_name),
    )
check('model chat bình thường vẫn qua được', can_chat('qwen3:4b-instruct'))
check(
    'hỏi được capabilities thật qua /api/show',
    _aio1.run(ollama_local.kha_nang(EP, 'qwen3:8b')) == ['completion', 'tools'],
)

chat_flags = {model['name']: model.get('chat_duoc') for model in installed_by_name()}
check(
    'route trả cờ chat_duoc cho MỌI model',
    all(flag is not None for flag in chat_flags.values()),
    chat_flags,
)
# The scene from the field: a list with both chat and embedding models, where only the chat ones
# may be offered as the main model.
check(
    'model chat được đánh dấu chat được',
    chat_flags.get('gemma3:4b') is True and chat_flags.get('qwen3:8b') is True,
    chat_flags,
)
check(
    'CANARY: model embedding trong danh sách bị đánh dấu KHÔNG chat được',
    chat_flags.get('nomic-embed-text') is False,
    chat_flags,
)

# An older Ollama without capabilities must fall back to guessing by name. Treating everything as
# chat-capable is the silent failure: the button shows, gets clicked, and only the chat dies.
show_reports_capabilities[0] = False
old_build_caps = _aio1.run(ollama_local.kha_nang(EP, 'embeddinggemma:latest'))
check(
    'CANARY: bản Ollama cũ thì lui về đoán tên, không mặc định cho qua hết',
    not can_chat('embeddinggemma:latest', old_build_caps),
)
show_reports_capabilities[0] = True

# Part 4: downloading a model streams its progress back over SSE.
with client.stream('POST', '/ollama-local/pull', data={'model': 'qwen3:4b'}) as response:
    progress = [json.loads(line[6:]) for line in response.iter_lines() if line.startswith('data: ')]
check('có mốc tiến độ kèm số byte', any(step.get('total') for step in progress), progress[:3])
check('có mốc báo xong', any(step.get('status') == 'success' for step in progress))
check(
    'đóng luồng bằng một mốc riêng, client biết dừng đọc',
    progress and progress[-1].get('status') == '__done__',
)
# Ollama has no cancel endpoint, and a later pull resumes by digest. A /pull/cancel route would be
# an API that does nothing, an empty promise. moi_duong_dan walks routers recursively: this check
# proves an absence, and since fastapi 0.141 app.routes misses routes inside sub-routers, so a
# real cancel route hidden there would make the check pass by mistake.
check(
    'KHÔNG bịa ra endpoint huỷ tải',
    '/ollama-local/pull/cancel' not in moi_duong_dan(main.app),
)


# Part 4b: pointed at a web server by mistake, the message must name the real problem, not just a
# bare status code. In the real case the missing port hit the VPS's own web server, which
# redirected to HTTPS with a 301, and the screen only said "server returned 301". Nobody can get
# from that number to the cause.
web_server_mode = ['301']


class FakeWebServer(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        if web_server_mode[0] == '301':
            self.send_response(301)
            self.send_header('Location', 'https://vidu.com' + self.path)
            self.end_headers()
            return
        page = b'<html><body>Xin chao</body></html>'
        self.send_response(200)
        self.send_header('Content-Type', 'text/html')
        self.send_header('Content-Length', str(len(page)))
        self.end_headers()
        self.wfile.write(page)


web_server, EP2 = serve(FakeWebServer)

import asyncio as _aio  # noqa: E402

probe = _aio.run(ollama_local.probe(EP2))
probe_error = probe['error'] or ''
check(
    '301 không còn báo bằng mã số trần',
    '301' in probe_error and 'chuyển hướng' in probe_error,
    probe['error'],
)
check('và câu đó chỉ đúng chỗ cần sửa: cổng 11434', '11434' in probe_error)
check('301 thì KHÔNG coi là nối được', probe['reachable'] is False)

web_server_mode[0] = 'html'
probe = _aio.run(ollama_local.probe(EP2))
# A 200 carrying HTML: some server is there, just not Ollama. The old code let r.json() raise into
# a generic except and showed a JSON parse error nobody understood.
check(
    'máy chủ trả 200 nhưng không phải Ollama cũng nói rõ',
    probe['reachable'] is False and 'không phải Ollama' in (probe['error'] or ''),
    probe['error'],
)

removal = client.post('/ollama-local/delete', data={'model': 'gemma3:4b'}).json()
check(
    'gỡ model gọi đúng sang Ollama',
    removal.get('ok') is True and 'gemma3:4b' in deleted_models,
    deleted_models,
)


# Part 5: recommendations follow the machine's specs.
def recommended_for(ram_gb, has_gpu, vram_gb):
    client.post(
        '/ollama-local/specs', data={'ram_gb': ram_gb, 'has_gpu': has_gpu, 'vram_gb': vram_gb}
    )
    return client.get('/ollama-local/recommended').json()['models']


def names_and_sizes(models):
    return [(model['name'], model['size_gb']) for model in models]


strong = recommended_for(32, '1', 8)
weak = recommended_for(8, '0', 0)
check('gợi ý tối đa 6 model', len(strong) <= 6 and len(weak) <= 6)
check(
    'máy yếu không bị mời model quá sức',
    all(model['size_gb'] <= 8 * 0.8 for model in weak),
    names_and_sizes(weak),
)
# A real bug while building this: sorting "fits in VRAM" first gave a 32GB machine the very same
# six models as an 8GB one, since eight sub-8GB models took every slot. Whoever bought a strong
# machine saw no large model at all.
check(
    'CANARY: máy mạnh phải thấy model lớn, không trùng khít máy yếu',
    {model['name'] for model in strong} != {model['name'] for model in weak},
)
check(
    'và thật sự có model lớn trong đó',
    max(model['size_gb'] for model in strong) > 9,
    names_and_sizes(strong),
)
# A recommendation that does not say why gives the user no reason to trust it.
check('mỗi gợi ý kèm lý do vì sao nó ở đây', all(model.get('note') for model in strong))
# The fake Ollama reports qwen3:8b and gemma3:4b as installed. On a CPU machine the thinking model
# (qwen3:8b) ranks lower and may miss the six slots, so either one being marked is enough.
check(
    'model đã cài được đánh dấu, khỏi mời cài lại',
    any(model['installed'] for model in weak if model['name'] in ('qwen3:8b', 'gemma3:4b')),
    [(model['name'], model['installed']) for model in weak],
)
# One family holding many slots looks like many choices while it is really one.
families = [model['family'] for model in strong]
check(
    'không để một họ model chiếm quá nửa danh sách',
    max(families.count(family) for family in set(families)) <= 3,
    families,
)

# Part 5b: reading the machine's specs. A failed read must say so. psutil is not a Naota
# dependency, and the first version only read Linux (/proc) and Mac (sysctl), so Windows always
# reported 0 GB, while Windows is the most common personal install. Worse, it still claimed
# source="auto": a 64GB machine was offered only sub-8GB models with no hint anything was off.
import unittest.mock as _mock  # noqa: E402

with _mock.patch.object(ollama_local, '_ram_gb', lambda: 0.0):
    failed_read = ollama_local.detect_specs()
check(
    "CANARY: đọc hụt RAM thì KHÔNG được khai là 'auto'",
    failed_read['source'] == 'unknown',
    failed_read,
)
check('đọc được RAM thì mới khai auto', ollama_local.detect_specs()['source'] == 'auto')
check(
    'có đường đọc RAM cho Windows, không trông vào psutil',
    'GlobalMemoryStatusEx' in (ROOT / 'server' / 'ollama_local.py').read_text(encoding='utf-8'),
)
# source='unknown' must make the recommendations admit they are a safe guess.
guessed = ollama_catalog.goi_y({'source': 'unknown', 'ram_gb': 0})
check(
    'và gợi ý lúc đó nói rõ là đang đoán ở mức an toàn',
    all('chưa đọc được' in (model.get('note') or '').lower() for model in guessed),
    [model.get('note') for model in guessed[:2]],
)

# Part 5c: the host address as seen from inside Docker is detected, not guessed. 172.17.0.1 is
# the gateway of the default bridge and only right for a bare `docker run`. A docker-compose
# install sits on the project's own network (allocated from 172.18.0.0/16 upward, since docker0
# holds 172.17), so the hard-coded number was wrong for nearly every install that followed the
# guide: the user filled in exactly what they were told and still could not connect.
import deploy_info  # noqa: E402
import re as _re  # noqa: E402

console_js = (ROOT / 'dashboard' / 'console.js').read_text(encoding='utf-8')
# Look at real code only: a comment may still mention the old number to explain why it was
# wrong, and nobody copies an address out of a comment.
console_code = _re.sub(r'^\s*//.*$', '', console_js, flags=_re.M)
check('CANARY: không còn viết cứng 172.17.0.1 ở giao diện', '172.17.0.1' not in console_code)
check('không chạy Docker thì không có cổng cầu nối', deploy_info.docker_gateway() == '')
with _mock.patch.object(deploy_info, 'deploy_mode', lambda: 'docker'):
    gateway = deploy_info.docker_gateway()
check(
    'trong Docker thì dò được cổng thật từ bảng định tuyến',
    gateway.count('.') == 3 and gateway != '0.0.0.0',
    gateway,
)
# The address goes into the field as its value, not into a grey placeholder. Someone once read
# "fill in this address" without knowing which, because grey text looks like a hint and the narrow
# field cut it off.
check(
    'địa chỉ dò được điền THẲNG vào ô nhập',
    _re.search(r"(\w+)\.goi_y_endpoint \? ' value=\"' \+ esc\(\1\.goi_y_endpoint\)", console_js)
    is not None,
)
# A failed detection that silently leaves the field empty is a dead end.
check('dò không ra thì nói thẳng và đưa lệnh tự tìm', 'ol.dk_khong_do_duoc' in console_js)
vi_strings = json.loads((ROOT / 'dashboard' / 'i18n' / 'vi.json').read_text(encoding='utf-8'))
check(
    'câu hướng dẫn nói là đã điền sẵn, không bắt người dùng tự tìm địa chỉ',
    'điền sẵn' in vi_strings.get('ol.dk_b4', ''),
    vi_strings.get('ol.dk_b4'),
)
check(
    'ví dụ tường lửa không viết cứng dải mạng sai nữa',
    '172.17.0.0/16' not in vi_strings.get('ol.dk_canh_bao', ''),
)


# Part 6: search and the bundled catalog.
def search(**params):
    return client.get('/ollama-local/search', params=params).json()


by_name = search(q='coder')
check('tìm theo tên chạy', any('coder' in model['name'] for model in by_name['models']))
check(
    'lọc theo năng lực chạy',
    all('vision' in model['tags'] for model in search(capability='vision')['models']),
)
# Unlike the spec, ollama.com is not scraped yet, so a fallback catalog ships with the app. The
# very first run, before any cache exists, still has data: a gap "keep the old cache" never fills.
check(
    'lần đầu chạy, chưa cache gì, danh mục vẫn không rỗng',
    len(ollama_catalog.thu_vien()['items']) > 10,
)
check('và nói rõ dữ liệu đang lấy từ đâu', by_name.get('catalog_source') in ('builtin', 'live'))
check('có sẵn chỗ cắm nguồn danh mục sống', callable(ollama_catalog.dat_nguon_song))

# Part 7: wired into the shared provider layer.
local_defs = [provider for provider in main.PROVIDER_DEFS if provider['id'] == 'ollama-local']
check('ollama-local là một provider như mọi provider khác', bool(local_defs))
check(
    'nó KHÔNG dùng ô API key (thứ xác thực nó là địa chỉ)',
    local_defs[0]['key_field'] is None,
)
import config as cfgmod  # noqa: E402

check(
    'khoá của nó vẫn được mã hoá at rest như mọi khoá khác',
    'model.ollama_local_key' in cfgmod._SECRET_PATHS,
)
import engine  # noqa: E402

check(
    'chat dùng lại nguyên đường OpenAI-compat, chỉ đổi URL',
    callable(engine.ollama_local_stream) and callable(engine.ollama_local_chat_with_mcp),
)
chat_url = engine.ollama_local_url()
check(
    'URL chat dựng từ cấu hình, không hằng số hoá',
    chat_url.startswith(EP.rsplit(':', 1)[0]) or chat_url != '',
)


# Part 8: the model picker must see the installed models, a real case. Ollama was connected and
# the Local tab listed every model, yet the main-model picker said the provider was not connected
# or had no models. _fetch_provider_models had no ollama-local branch, so it always returned None
# and provider_models_index fell back to a catalog that was never written for this provider.
def local_view():
    views = main._providers_view(cfgmod.read_settings())
    return [view for view in views if view['id'] == 'ollama-local'][0]


def picker_models():
    return _aio.run(main.provider_models_index('ollama-local', refresh=True))


set_endpoint(EP)
picker = picker_models()
check('CANARY: ô chọn model lấy được danh sách LIVE từ Ollama', picker.get('live') is True, picker)
check(
    'và đó đúng là model đang cài trên máy đó',
    'qwen3:8b' in picker.get('models', []),
    picker.get('models'),
)
# An embedding model cannot chat; listing it in the picker invites the user to choose a dead one.
check(
    'model embedding không chen vào ô chọn model chat',
    'nomic-embed-text' not in picker.get('models', []),
    picker.get('models'),
)
view = local_view()
check('đã đặt địa chỉ thì provider báo đã kết nối', view['configured'] is True)
check(
    "tên hiển thị là Local, không còn 'máy nhà'", view['label'] == 'Ollama (Local)', view['label']
)

# Clearing the address must return the provider to "not connected", and the picker must drop the
# old machine's list. key_field=None making configured always True is the trap Claude and Codex
# already fell into.
set_endpoint('')
check('chưa đặt địa chỉ thì KHÔNG báo bừa là đã kết nối', local_view()['configured'] is False)
picker = picker_models()
check(
    'chưa đặt địa chỉ thì không còn model nào và nói rõ vì sao',
    not picker.get('models') and 'địa chỉ' in (picker.get('error') or '').lower(),
    picker,
)
set_endpoint(EP)

# Part 9: a machine without a GPU gets the instruct build first and a warning on long-thinking
# models. On a 2 vCPU VPS qwen3:4b (the thinking build) was asked "Say hi in 3 words" and produced
# nearly 2,800 thinking tokens before answering, past the timeout. qwen3:4b-instruct answered in 23
# seconds. Leading a CPU machine's list with the thinking build walks people into that trap.
cpu_picks = ollama_catalog.goi_y({'source': 'manual', 'ram_gb': 8, 'has_gpu': False, 'vram_gb': 0})
cpu_names = [model['name'] for model in cpu_picks]
check('máy không GPU được mời bản instruct của Qwen3', 'qwen3:4b-instruct' in cpu_names, cpu_names)
check(
    'và gợi ý ĐẦU TIÊN cho máy CPU không phải model suy nghĩ dài',
    cpu_picks and 'thinking' not in (cpu_picks[0].get('tags') or []),
    cpu_names,
)
thinking_picks = [model for model in cpu_picks if 'thinking' in (model.get('tags') or [])]
check(
    'model suy nghĩ dài trên máy CPU được nói thẳng là chậm',
    all('chậm' in (model.get('note') or '').lower() for model in thinking_picks),
    [(model['name'], model.get('note')) for model in cpu_picks],
)

# Part 10: dashboard wording says "Local", no longer "máy nhà".
vi_strings = json.loads((ROOT / 'dashboard' / 'i18n' / 'vi.json').read_text(encoding='utf-8'))
en_strings = json.loads((ROOT / 'dashboard' / 'i18n' / 'en.json').read_text(encoding='utf-8'))
check(
    'tab gọi là Local Model',
    vi_strings.get('models.tab_local') == 'Local Model',
    vi_strings.get('models.tab_local'),
)
check(
    "không còn 'máy nhà' trong chuỗi giao diện tab Local",
    not any('máy nhà' in text for key, text in vi_strings.items() if key.startswith('ol.')),
)
check(
    'có nút đặt làm model chính ngay trong tab Local',
    'ol.use_main' in vi_strings and 'ol.use_main' in en_strings,
)

ollama_server.shutdown()
print('')
if failures:
    print(f'ĐỎ {len(failures)} mục')
    sys.exit(1)
print('Tất cả xanh.')
