"""Chatting with a HOME-MACHINE Ollama model must run on the Ollama engine and
never drop to `claude`.

    python tests/run.py ollama_local_dinh_tuyen     (NO network)

The bug: pick the local model `qwen3:4b-instruct`, type "hello", and Naota replied
"There's an issue with the selected model (qwen3:4b-instruct). It may not exist
or you may not have access to it." That sentence is NOT in Naota's source; the
`claude` binary prints it. The badge under the reply read `cli ·
qwen3:4b-instruct`, so the turn had been handed to Claude Code along with an
Ollama model name.

Root cause: `ollama-local` has `key_field = None`, because what authenticates it
is an ADDRESS, not a key. Yet every routing gate in main.py asks `kind == "api"
and api_key` to decide whether an API provider can run, and a key that is always
empty fails every API branch and falls through to the last one, the CLI.
`aux_engine` had long exempted this provider from the empty-key check (agents
worked); only the chat path was forgotten.

Two guards, one canary each; drop either and the bug returns in a slightly
different shape:
  1. `_provider_key` turns the ADDRESS into a usable key, so the gates come out right on their own.
  2. The CLI branch no longer carries another provider's model name: falling back to the default
     brain is intended, but the MODEL must fall back with it, or it becomes
     `claude --model qwen3:4b-instruct`."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import re
import sys

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

failed_labels = []


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_labels.append(label)


import main  # noqa: E402

# Fetched with getattr: if the helper is missing, the test should report it briefly and carry
# on to the routing checks below, which are what reveal the real illness. A traceback right
# here would show "helper missing" in the log, not "the chat went to the wrong engine".
provider_key = getattr(main, '_provider_key', None)
OLLAMA_LOCAL = main._provider_def('ollama-local')
LOCAL_MODEL = 'qwen3:4b-instruct'
WITH_ADDRESS = {
    'main': {'provider': 'ollama-local', 'model': LOCAL_MODEL},
    'ollama_local_endpoint': 'http://127.0.0.1:11434',
}
PIN_TO_LOCAL = {'pinned_provider': 'ollama-local', 'pinned_model': LOCAL_MODEL}

# ---- 1. The address authenticates, not a key ----
expect(
    'card Ollama máy nhà vẫn KHÔNG đòi khoá (key_field None)',
    OLLAMA_LOCAL['key_field'] is None and OLLAMA_LOCAL['kind'] == 'api',
)
expect('có hàm dịch địa chỉ thành khoá dùng được', callable(provider_key))
provider_key = provider_key or (lambda *a, **k: '')
expect(
    'có địa chỉ, không đặt khoá → vẫn ra một khoá dùng được',
    provider_key(WITH_ADDRESS, OLLAMA_LOCAL) == 'local',
)
expect(
    'người dùng có đặt khoá (Ollama sau reverse proxy) → dùng đúng khoá đó',
    provider_key({**WITH_ADDRESS, 'ollama_local_key': 'bi-mat'}, OLLAMA_LOCAL) == 'bi-mat',
)
expect(
    'CANARY: chưa đặt địa chỉ thì khoá RỖNG THẬT (ghim rơi về mặc định chung)',
    provider_key({'ollama_local_endpoint': ''}, OLLAMA_LOCAL) == '',
)
expect(
    'nhà khác không bị hàm này đụng tới',
    provider_key({'groq_api_key': 'gsk_x'}, main._provider_def('groq')) == 'gsk_x',
)

# ---- 2. Home-machine Ollama as the main model ----
provider, kind, key, model = main._chat_provider(WITH_ADDRESS)
expect(
    'model chính Ollama máy nhà → định tuyến đúng nhà, đúng tên model',
    provider == 'ollama-local' and kind == 'api' and model == LOCAL_MODEL,
)
# This is the invariant that actually broke: all 8 routing gates in main.py ask exactly this
# expression, so when it holds, all 8 hold.
expect(
    "CANARY: cổng `kind == 'api' and api_key` cho qua (8 cổng định tuyến đều hỏi câu này)",
    bool(kind == 'api' and key),
)

# ---- 3. Session pins ----
provider, kind, key, model = main._chat_provider_for_session(WITH_ADDRESS, PIN_TO_LOCAL)
expect(
    'CANARY: ghim phiên vào Ollama máy nhà KHÔNG bị coi là ghim hỏng',
    provider == 'ollama-local' and model == LOCAL_MODEL and bool(key),
)

# Removing the address after pinning really breaks the pin; it must fall back to the shared
# default instead of killing the turn.
provider, kind, key, model = main._chat_provider_for_session(
    {'main': {'provider': 'anthropic-cli', 'model': 'opus'}, 'ollama_local_endpoint': ''},
    PIN_TO_LOCAL,
)
expect(
    'gỡ địa chỉ sau khi ghim → rơi về mặc định chung như mọi ghim hỏng khác',
    provider == 'anthropic-cli' and model == 'opus',
)

main_src = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')

# ---- 4. The model bar has to tell the truth ----
# This is the "broken pin" label from the screenshot: /sessions/{id}/meta computed pin_ok from
# the key, so a working home Ollama was still labelled broken. Both places must read the key
# THE SAME WAY.
expect(
    'CANARY: pin_ok dùng chung cách giải nghĩa khoá với đường định tuyến',
    # The check moved into `_pin_health`, shared by /sessions/{id}/meta and the Naota Core card.
    'if spec.get("kind") == "api" and not _provider_key(mcfg, spec):' in main_src
    and 'healthy, limited_until = _pin_health(model_cfg, pinned)' in main_src
    and 'row["pin_ok"] = healthy' in main_src
    and 'key = mcfg.get(d["key_field"], "") if d and d.get("key_field") else ""' not in main_src,
)

# ---- 5. The CLI branch must not carry another provider's model name ----
expect(
    'CANARY: nhánh Claude Code chỉ nhận model khi provider ĐÚNG là anthropic-cli',
    # Web branch guards inline; Telegram branch through `own_model`. Both must exist, and every
    # `cli.model =` assignment must take one of these guarded forms.
    'cli.model = (t.api_model if t.prov == "anthropic-cli" else "") or' in main_src
    and 'own_model = turn.api_model if turn.prov == "anthropic-cli" else ""' in main_src
    and 'cli.model = own_model or turn.mcfg.get("claude_model")' in main_src
    and len(re.findall(r'^\s*cli\.model = ', main_src, re.M)) == 2,
)
expect(
    'CANARY: không còn chỗ nào ném thẳng api_model cho binary `claude`',
    re.search(r'cli\.model = (?:\w+\.)?api_model or', main_src) is None,
)

if failed_labels:
    print(f'\nFAIL {len(failed_labels)} muc: ' + ', '.join(failed_labels))
    sys.exit(1)
print('\nOK - test_ollama_local_dinh_tuyen: tat ca pass')
