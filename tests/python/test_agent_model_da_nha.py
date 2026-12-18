"""An agent can pick a model from ANY provider, and runs on exactly the provider that was picked.

The request: the model picker of an agent (Studio) only offered Claude and ChatGPT, and it should
be as complete as the main model picker.

Why this is not just "add an option to the <select>": the agent engine
(`_workflow_agent_helpers._mk`) used to know two branches only. A gpt* model ran on Codex, and
everything else was pushed into `c.model` of the Claude Code engine. Fixing only the UI would let a
user pick Gemini or OpenRouter and the agent would quietly run Claude with a model name it does not
know: no error, no warning, and the bill goes to the wrong provider. This file locks both ends:

  * BACK end : `_mk` must hand the model of another provider to aux_engine.swap, and must NOT
               assign that model to the Claude engine.
  * FRONT end: the list shown to users may only contain providers for which aux_engine can build
               an engine. Showing antigravity-cli or ollama would be an empty promise, because the
               server would fall back to Claude.

Run:
    python tests/python/test_agent_model_da_nha.py"""

import os
import tempfile

from _paths import ROOT, SERVER  # noqa: E402,F401

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-agentmodel-'))

import aux_engine  # noqa: E402
import main  # noqa: E402

failed = []


def record(label: str, passed: bool, detail=None) -> None:
    print(
        ('PASS: ' if passed else 'FAIL: ')
        + label
        + ('' if passed or detail is None else f'  [{detail}]')
    )
    if not passed:
        failed.append(label)


# Part 1: the offered list equals the list that really runs. This is the rule against empty promises:
# if a provider is added to AGENT_PROVIDERS before aux_engine can build an engine for it, this
# test goes red at once, instead of a user finding an agent that silently runs on another provider.
usable = {
    aux_engine.CLAUDE,
    aux_engine.CODEX,
    aux_engine.GROK_CLI,
    aux_engine.ANTIGRAVITY,
} | set(aux_engine.API_PROVIDERS)
record(
    'mọi nhà trong AGENT_PROVIDERS đều có bộ dựng engine ở aux_engine',
    set(main.AGENT_PROVIDERS) <= usable,
    sorted(set(main.AGENT_PROVIDERS) - usable),
)
record(
    'có đủ cả CLI lẫn API (không còn chỉ Claude + ChatGPT)',
    len(main.AGENT_PROVIDERS) >= 7,
    len(main.AGENT_PROVIDERS),
)
for provider_id in (
    'anthropic-cli',
    'openai-oauth',
    'grok-cli',
    'antigravity-cli',
    'openrouter',
    'anthropic-api',
    'openai',
    'gemini',
    'groq',
    'ollama',
):
    record(f'có nhà {provider_id}', provider_id in main.AGENT_PROVIDERS)
record(
    'đủ mọi nhà ở trang Models',
    len(main.AGENT_PROVIDERS) == len(main.PROVIDER_DEFS),
    len(main.AGENT_PROVIDERS),
)


# The Studio UI filters on this flag, so it has to match AGENT_PROVIDERS exactly.
providers = {
    view_entry['id']: view_entry for view_entry in main._providers_view(main.cfgmod.read_settings())
}
record(
    'mọi provider đều có cờ agent_ok',
    all('agent_ok' in view_entry for view_entry in providers.values()),
)
record(
    'agent_ok khớp đúng AGENT_PROVIDERS',
    all(
        view_entry['agent_ok'] == (prov_id in main.AGENT_PROVIDERS)
        for prov_id, view_entry in providers.items()
    ),
    [
        prov_id
        for prov_id, view_entry in providers.items()
        if view_entry['agent_ok'] != (prov_id in main.AGENT_PROVIDERS)
    ],
)


# Part 2: choosing the provider. A saved provider wins; an old agent with none saved is inferred
# the way it always was (gpt* means Codex, a Claude model means Claude Code).
record(
    'nhà lưu sẵn thắng phép suy',
    main._agent_model_provider('gpt-5-codex', 'openrouter') == 'openrouter',
)
record(
    'cùng tên model, khác nhà -> theo đúng nhà đã lưu',
    main._agent_model_provider('gemini-2.5-pro', 'gemini') == 'gemini'
    and main._agent_model_provider('gemini-2.5-pro', 'openrouter') == 'openrouter',
)
record(
    'agent CŨ (chưa lưu nhà): gpt* vẫn ra Codex như trước',
    main._agent_model_provider('gpt-5-codex', '') == 'openai-oauth',
)
record(
    'agent CŨ: model Claude vẫn ra Claude Code như trước',
    main._agent_model_provider('opus', '') == 'anthropic-cli',
)
record(
    'nhà lạ (client cũ / gõ tay) rơi về phép suy chứ không tin bừa',
    main._agent_model_provider('opus', 'nha-khong-co-that') == 'anthropic-cli',
)


# Part 3: the engine builder must run the provider that was chosen. aux_engine.swap is replaced by a
# recorder, so no real engine is built.
_swap_real = aux_engine.swap
labels = {}


def _swap_fake(engine, **options):
    labels.clear()
    labels.update(options.get('spec') or {})
    labels['tag'] = options.get('tag')
    return engine


aux_engine.swap = _swap_fake
try:
    make_engine, _sysprompt, _log, _learn = main._workflow_agent_helpers('brain', None)

    labels.clear()
    engine = make_engine('prompt hệ thống', 'openai/gpt-4o-mini', 'openrouter')
    record(
        'model nhà khác được chuyển sang aux_engine đúng nhà + đúng tên',
        labels.get('provider') == 'openrouter' and labels.get('model') == 'openai/gpt-4o-mini',
        labels,
    )
    record(
        'KHÔNG nhét model nhà khác vào engine Claude (gốc của lỗi chạy nhầm nhà)',
        getattr(engine, 'model', None) != 'openai/gpt-4o-mini',
        getattr(engine, 'model', None),
    )

    labels.clear()
    make_engine('x', 'grok-4.6', 'grok-cli')
    record('Grok Build CLI cũng đi qua aux_engine', labels.get('provider') == 'grok-cli', labels)

    labels.clear()
    make_engine('x', 'claude-sonnet-4-5', 'antigravity-cli')
    record(
        'Antigravity CLI cũng đi qua aux_engine',
        labels.get('provider') == 'antigravity-cli',
        labels,
    )

    labels.clear()
    make_engine('x', 'qwen3-coder', 'ollama')
    record('Ollama Cloud cũng đi qua aux_engine', labels.get('provider') == 'ollama', labels)

    labels.clear()
    engine2 = make_engine('x', 'opus', 'anthropic-cli')
    record('Claude Code giữ nguyên đường cũ (không qua aux_engine)', not labels, labels)
    record('model Claude vẫn được gán vào engine Claude', getattr(engine2, 'model', None) == 'opus')

    labels.clear()
    cli3 = make_engine('x', '', '')
    record('để Mặc định thì không ép nhà nào', not labels, labels)

    # Safety rail promised in docs/07: a workflow running in the BACKGROUND with limited tools always
    # uses Claude Code, even if another provider was chosen. The limit lives in that CLI's own
    # allowed/disallowed tools, while other providers get their tools from the hub and cannot carry the
    # limit. The older Codex branch already followed this rule and the newer branches must do the same.
    make_engine_limited, _s2, _l2, _h2 = main._workflow_agent_helpers('brain', ['Read'])
    labels.clear()
    make_engine_limited('x', 'openai/gpt-4o-mini', 'openrouter')
    record(
        'chế độ giới hạn công cụ vẫn ở lại Claude Code (không nới quyền lén)', not labels, labels
    )
finally:
    aux_engine.swap = _swap_real


# Part 4: the agent file stores the provider and reads it back.
main_src = (SERVER / 'main.py').read_text(encoding='utf-8')
record('save_agent nhận model_provider', 'model_provider: str = Form("")' in main_src)
record(
    'chỉ ghi nhà hợp lệ vào file agent',
    'provider_id if provider_id in AGENT_PROVIDERS else ""' in main_src,
)
record(
    'agents_index trả model_provider cho giao diện',
    '"model_provider": meta.get("model_provider", "")' in main_src,
)
record('_agent_sysprompt trả kèm nhà', '(meta.get("model_provider") or "").strip()' in main_src)


# The four places that unpack the tuple and the four places that build an engine must change
# together, because one that is missed silently loses the chosen provider. Structure is checked at
# every call site instead of pinning the total number of calls in main.py to the workflow branches,
# since the private chat uses the same helper.
import ast

engine_calls = [
    n
    for n in ast.walk(ast.parse(main_src))
    if isinstance(n, ast.Assign)
    and isinstance(n.value, ast.Call)
    and isinstance(n.value.func, ast.Name)
    and n.value.func.id in ('_agent_sysprompt', 'agent_sysprompt')
]
record(
    'mọi lời gọi sysprompt đều bóc đủ 4 phần',
    bool(engine_calls)
    and all(
        len(n.targets) == 1 and isinstance(n.targets[0], ast.Tuple) and len(n.targets[0].elts) == 4
        for n in engine_calls
    ),
)
record(
    'mọi chỗ bóc tuple đều lấy cả provider',
    main_src.count('system_text, model, provider = ')
    + main_src.count('checker_model, checker_provider = ')
    == 4,
)
record(
    'mọi chỗ dựng engine đều truyền provider xuống',
    # The step engine also gets the step's own `tools:` as a 4th argument, and (#1302) each call
    # goes on with the assistant's own reasoning level, so the argument list does not close
    # right after the provider.
    main_src.count('(system_text, model, provider, extra_tools,')
    + main_src.count('(check_system, checker_model, checker_provider,')
    == 4,
)
record(
    'router đổi model thì bỏ nhà cũ (không ép model Claude qua nhà khác)',
    'model = picked\n' in main_src and 'provider = ""' in main_src,
)

print()
if failed:
    print(f'FAIL - test_agent_model_da_nha: {len(failed)} lỗi: ' + ', '.join(failed))
    raise SystemExit(1)
print('OK - test_agent_model_da_nha: tất cả pass')
