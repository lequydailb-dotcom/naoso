"""The Ollama Cloud provider.

Run alone:  python tests/run.py ollama

Earlier versions wired up both Ollama routes, a model running at home and the hosted Cloud.
Naota lives on a VPS, so only Cloud matters and the home route was removed entirely.

Removing it simplified the code more than it cost. The home route needed its own address field,
`host_field`, the only special case anywhere in the provider layer, which dragged along an extra
branch in `_providers_view`, another in the dashboard card and a helper that picked a route from
the key. With all of that gone Ollama has exactly the shape of Groq or Gemini: paste a key, done.

Two things are guarded. First, Ollama Cloud really works: a chat turn takes Ollama's own branch
and does not drop into the Anthropic fallback at the end of `_api_stream`, the branch that
silently swallows any provider someone forgot to wire up. Second, nothing of the home route is
left half alive.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import re
import sys
import tempfile
import types

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-ollama-')

import config as cfg  # noqa: E402
import engine  # noqa: E402
import main  # noqa: E402

problems = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        problems.append(label)


def source(*parts):
    return ROOT.joinpath(*parts).read_text(encoding='utf-8')


# Part 1: an ordinary API provider with no special case left.
provider = main._provider_def('ollama')
default_model_cfg = cfg._DEFAULT['model'] or {}
check('có nhà cung cấp ollama', bool(provider))
check('thuộc nhóm API (đi qua hub, không chạy lệnh máy)', provider.get('kind') == 'api')
check('nhận diện bằng API key như mọi provider API', provider.get('key_field') == 'ollama_key')
check('CANARY: không còn ô địa chỉ riêng', 'host_field' not in provider)
check('nhãn nói rõ đây là bản Cloud', 'Cloud' in (provider.get('label') or ''))
# Ollama's model list changes all the time and /provider/models loads the live one, so any
# guessed list would offer models the user's account does not have.
check('không đoán hộ danh sách model', provider.get('default_models') == [])
check('key có chỗ trong cấu hình mặc định', 'ollama_key' in default_model_cfg)
check('CANARY: key được mã hoá như mọi key khác', 'model.ollama_key' in cfg._SECRET_PATHS)
check('CANARY: cấu hình không còn ô địa chỉ', 'ollama_host' not in default_model_cfg)

# Part 2: a fixed endpoint, no longer assembled from settings.
check('gọi thẳng máy chủ Ollama Cloud', engine.OLLAMA_BASE == 'https://ollama.com')
check('dùng đường chat chuẩn OpenAI', engine.OLLAMA_URL == 'https://ollama.com/v1/chat/completions')
engine_py = source('server', 'engine.py')
check('CANARY: không còn hàm dựng URL theo địa chỉ', 'def ollama_url(' not in engine_py)
check('CANARY: không còn địa chỉ máy nhà trong mã', '11434' not in engine_py)

# Part 3: chosen as the main model, every route points at Ollama.
settings = {'model': dict(cfg._DEFAULT['model'])}
main._set_main_model(settings, 'ollama', 'gpt-oss:120b-cloud')
model_cfg = settings['model']
check(
    'đặt được làm model chính',
    model_cfg['main'] == {'provider': 'ollama', 'model': 'gpt-oss:120b-cloud'},
)
check('engine legacy khớp theo', model_cfg['engine'] == 'ollama')
model_cfg['ollama_key'] = 'sk-cloud-test'
chat_provider, chat_kind, chat_key, chat_model = main._chat_provider(model_cfg)
check('lượt chat định tuyến về ollama', chat_provider == 'ollama' and chat_kind == 'api')
check('CANARY: mang đúng key vào lượt chat', chat_key == 'sk-cloud-test')
check('giữ đúng model đã chọn', chat_model == 'gpt-oss:120b-cloud')

# Part 4: a chat turn genuinely enters the Ollama branch. `_api_stream` ends with
# `return engine.anthropic_stream(...)`, the fallback that swallows unwired providers without a
# word: the question goes to Anthropic carrying Ollama's key and fails with an unrelated
# authentication error.
calls = {}
saved_engine = (engine.ollama_stream, engine.ollama_chat_with_mcp, engine.anthropic_stream)


async def stub_ollama_stream(api_key, model, messages, reasoning='off'):
    calls['stream'] = {'key': api_key, 'model': model}
    yield {'type': 'text', 'content': 'ok'}


async def stub_anthropic_stream(*_args, **_options):
    calls['anthropic'] = True
    yield {'type': 'text', 'content': 'sai nhánh'}


async def stub_ollama_tools(api_key, model, messages, reasoning, tools, route):
    calls['mcp'] = {'key': api_key, 'model': model, 'tools': len(tools or [])}
    yield {'type': 'text', 'content': 'ok'}


engine.ollama_stream = stub_ollama_stream
engine.ollama_chat_with_mcp = stub_ollama_tools
engine.anthropic_stream = stub_anthropic_stream
try:

    async def drain_one_turn():
        turn = main._api_stream(
            'ollama', 'sk-cloud-test', 'gpt-oss:120b-cloud', [{'role': 'user', 'content': 'chào'}]
        )
        async for _ in turn:
            pass

    asyncio.run(drain_one_turn())
    check('CANARY: lượt chat vào đúng nhánh Ollama', 'stream' in calls)
    check('CANARY: KHÔNG lặng lẽ rơi về Anthropic', 'anthropic' not in calls)
    check('key thật sự được mang theo', (calls.get('stream') or {}).get('key') == 'sk-cloud-test')
finally:
    engine.ollama_stream, engine.ollama_chat_with_mcp, engine.anthropic_stream = saved_engine

# Part 5: with MCP tools available Ollama acts as an agent, not just a chat box.
main_py = source('server', 'main.py')
check(
    'ollama nằm trong danh sách provider được phát tool',
    '"ollama", "openai-compat", "muse")' in main_py,
)
check('có nhánh gọi vòng tool cho ollama', 'engine.ollama_chat_with_mcp(*loop_args)' in main_py)
check(
    'CANARY: mã đã sạch hàm chọn địa chỉ',
    '_ollama_cfg' not in main_py and '_ollama_host' not in main_py,
)


# Part 6: listing models. Two endpoints are tried because the docs never say which is primary.
class FakeResponse:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body

    def raise_for_status(self):
        if self.status_code != 200:
            raise RuntimeError(f'HTTP {self.status_code}')

    def json(self):
        return self._body


def fake_httpx_module(responses):
    """`responses` maps a URL ending to (status, body). Requested URLs and their Authorization
    headers are recorded in the two lists returned alongside the module."""
    requested, authorizations = [], []

    class FakeClient:
        def __init__(self, *_args, **_options):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def get(self, url, headers=None, **_options):
            requested.append(url)
            authorizations.append((headers or {}).get('Authorization', ''))
            for ending, (status, body) in responses.items():
                if url.endswith(ending):
                    return FakeResponse(status, body)
            return FakeResponse(404, {})

    module = types.ModuleType('httpx')
    module.AsyncClient = FakeClient
    return module, requested, authorizations


def list_models(responses, model_cfg=None):
    module, requested, authorizations = fake_httpx_module(responses)
    sys.modules['httpx'] = module
    keyed = model_cfg if model_cfg is not None else {'ollama_key': 'sk-cloud'}
    try:
        model_ids = asyncio.run(main._fetch_provider_models('ollama', keyed))
    except Exception:  # noqa: BLE001 - both endpoints missing is a valid outcome: no models
        model_ids = None
    finally:
        sys.modules.pop('httpx', None)
    return model_ids, requested, authorizations


OPENAI_LIST = {'data': [{'id': 'gpt-oss:120b-cloud'}, {'id': 'qwen3-coder:480b-cloud'}]}
model_ids, requested, authorizations = list_models({'/v1/models': (200, OPENAI_LIST)})
check(
    'lấy được model qua đường chuẩn OpenAI',
    model_ids == ['gpt-oss:120b-cloud', 'qwen3-coder:480b-cloud'],
)
check('hỏi đúng máy chủ Cloud', bool(requested) and requested[0].startswith(engine.OLLAMA_BASE))
check(
    'CANARY: mang key theo khi hỏi model, không chỉ khi chat',
    bool(authorizations) and all(value == 'Bearer sk-cloud' for value in authorizations),
)

# When the OpenAI-style endpoint fails, Ollama's native one must be asked next. Skipping that
# step leaves a valid key with a page that still says no models were found.
model_ids, requested, _ = list_models(
    {
        '/v1/models': (404, {}),
        '/api/tags': (200, {'models': [{'name': 'gpt-oss:120b-cloud'}]}),
    }
)
check('CANARY: hụt đường chuẩn thì hỏi tiếp đường gốc Ollama', model_ids == ['gpt-oss:120b-cloud'])
check(
    'thử đúng thứ tự: chuẩn trước, gốc sau',
    len(requested) == 2
    and requested[0].endswith('/v1/models')
    and requested[1].endswith('/api/tags'),
)
# The tag is part of the name: "gpt-oss" and "gpt-oss:120b-cloud" are different models.
check('giữ nguyên tên kèm tag', model_ids == ['gpt-oss:120b-cloud'])

# No key pasted yet: going to the network would be pointless and only make the user wait.
model_ids, requested, _ = list_models({}, model_cfg={})
check('CANARY: chưa có key thì không gọi mạng', model_ids is None and not requested)

# Part 7: the dashboard shows a plain key card, with no address field.
console_js = source('dashboard', 'console.js')
check('CANARY: giao diện không còn nhánh theo địa chỉ', 'needs_host' not in console_js)
check('CANARY: không còn nút Kiểm tra địa chỉ', 'data-ph=' not in console_js)
# Without this entry the Ollama card reads "Change key (•••)" showing the last four characters
# of nothing.
check(
    'bảng key của giao diện biết ollama',
    re.search(r"""['"]ollama['"]: ['"]ollama_key['"]""", console_js) is not None,
)
mcp_list = re.search(r'const MCP_PROVIDERS = \[([^\]]*)\]', console_js)
check(
    'ollama vẫn nằm trong danh sách provider có MCP',
    bool(mcp_list) and re.search(r"""['"]ollama['"]""", mcp_list.group(1)) is not None,
)

print()
if problems:
    print(f'THẤT BẠI {len(problems)}: {problems}')
    sys.exit(1)
print('OK - test_ollama: tất cả pass')
