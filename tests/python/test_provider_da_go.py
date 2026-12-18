"""When a provider is removed, a user's OLD config pointing at it gets steered
back, instead of breaking silently.

    python tests/run.py provider_da_go       (NO network)

Background: an earlier release dropped the Gemini CLI engine for good. Anyone who
had it as their MAIN model updated and still had
`model.main.provider = "gemini-cli"` in `settings.json`, a provider that no longer
exists. Measured on a machine before the fix, the failure went like this:

  1. `_provider_def("gemini-cli")` returns None.
  2. NO card on the Models page carries the MAIN label, so the user cannot tell what is in use.
  3. `_chat_provider` falls back to the default `kind="cli"`, so chat turns run on CLAUDE CODE
     while passing along `model="gemini-2.5-pro"`, another vendor's model name.

None of the three steps prints an error. It is exactly the silent kind of breakage
this repo guards against everywhere, only this time on the MIGRATION path rather
than the run path, so no older test noticed.

Two safety nets, both checked here because each one catches a different case:

  - `config._nan_provider_da_go` fixes things while READING settings. It covers
    `aux_engine`, which reads settings directly instead of going through `main`.
  - `main._effective_main` checks the provider is still in `PROVIDER_DEFS`. It covers
    configs BUILT BY HAND elsewhere (dedicated bots, tests, a hand-edited file) that
    never pass through `read_settings`."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-dago-test-')

import config as cfgmod  # noqa: E402
import main  # noqa: E402
import aux_engine  # noqa: E402

failed_labels = []


def expect(label, passed, note=''):
    detail = ('  [' + str(note) + ']') if note and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + detail)
    if not passed:
        failed_labels.append(label)


REMOVED = 'gemini-cli'
APP_DEFAULT = 'anthropic-cli'


def provider_of(slot):
    return (slot or {}).get('provider')


def save_model_settings(**model_fields):
    """Write the given keys into settings.model through the normal write path, then
    read the settings back the way the app would."""
    settings = cfgmod.read_settings()
    settings['model'].update(model_fields)
    cfgmod.write_settings(settings)
    return cfgmod.read_settings()


expect('bảng provider đã gỡ có khai nó', REMOVED in cfgmod._PROVIDER_DA_GO)
expect(
    'CANARY: và nó THẬT SỰ không còn trong PROVIDER_DEFS '
    '(bảng kia mà kể tên một provider vẫn sống là nắn nhầm)',
    main._provider_def(REMOVED) is None,
)

# ---- 1. First net: fixed while reading settings ----
reread = save_model_settings(
    main={'provider': REMOVED, 'model': 'gemini-2.5-pro'},
    engine=REMOVED,
    auxiliary={'provider': REMOVED, 'model': 'gemini-2.5-flash'},
)
model_cfg = reread['model']
expect(
    'model chính trỏ vào provider đã gỡ -> nắn về rỗng',
    provider_of(model_cfg['main']) in ('', None),
    model_cfg['main'],
)
expect(
    'CANARY: trường legacy `engine` cũng phải nắn - bỏ sót nó là `_effective_main` '
    'suy ngược ra đúng provider vừa gỡ',
    model_cfg.get('engine') != REMOVED,
    model_cfg.get('engine'),
)
expect(
    'model việc nền cũng nắn',
    provider_of(model_cfg['auxiliary']) in ('', None),
    model_cfg['auxiliary'],
)

effective = main._effective_main(reread)
expect(
    'model chính hiệu lực về mặc định của app, không phải provider đã gỡ',
    effective['provider'] == APP_DEFAULT,
    effective,
)
chat_provider, _kind, _key, chat_model = main._chat_provider(model_cfg)
expect('lượt chat chạy bằng đúng engine mặc định', chat_provider == APP_DEFAULT, chat_provider)
expect(
    'CANARY: và KHÔNG mang theo model của nhà đã gỡ '
    "(đưa 'gemini-2.5-pro' cho Claude Code là hỏng câm)",
    chat_model != 'gemini-2.5-pro',
    chat_model,
)

main_cards = [card['id'] for card in main._providers_view(reread) if card['is_main']]
expect(
    'CANARY: trang Models có ĐÚNG MỘT thẻ mang nhãn MAIN '
    '(trước khi vá là KHÔNG thẻ nào, người dùng mở ra không biết đang dùng gì)',
    len(main_cards) == 1,
    main_cards,
)

aux_spec = aux_engine.read_spec(reread)
expect(
    'model việc nền cũng về mặc định, không giữ provider đã gỡ',
    aux_spec.get('provider') != REMOVED,
    aux_spec,
)

# ---- 2. Second net: a config built by hand, never read from disk ----
hand_built = {'model': {'main': {'provider': REMOVED, 'model': 'gemini-2.5-pro'}, 'engine': 'cli'}}
expect(
    'cfg dựng tay vẫn được `_effective_main` đỡ',
    main._effective_main(hand_built)['provider'] == APP_DEFAULT,
    main._effective_main(hand_built),
)
expect(
    'và `_chat_provider` theo đó',
    main._chat_provider(hand_built['model'])[0] == APP_DEFAULT,
)

# ---- 3. Valid configs are left alone ----
# Every safety net has to prove it does not catch the innocent. Steering away from a
# provider that still exists would silently throw the user off the brain they chose,
# which is worse than the bug being fixed.
for alive in ('anthropic-cli', 'grok-cli', 'openrouter', 'groq'):
    alive_cfg = {'model': {'main': {'provider': alive, 'model': 'm'}}}
    expect(
        f"provider còn sống '{alive}' KHÔNG bị nắn",
        main._effective_main(alive_cfg)['provider'] == alive,
        main._effective_main(alive_cfg),
    )

reread = save_model_settings(
    main={'provider': 'grok-cli', 'model': 'grok-4.6'},
    auxiliary={'provider': 'groq', 'model': 'llama-3.3-70b-versatile'},
)
expect(
    'đọc lại: cấu hình hợp lệ còn nguyên vẹn',
    provider_of(reread['model']['main']) == 'grok-cli'
    and provider_of(reread['model']['auxiliary']) == 'groq',
    (reread['model']['main'], reread['model']['auxiliary']),
)

# ---- 4. The warning is printed once per process ----
# `read_settings` runs constantly (every chat turn, every request); logging each time
# would bury real errors in the server log.
expect(
    'có cơ chế chống in lặp',
    isinstance(cfgmod._DA_BAO_GO, set) and len(cfgmod._DA_BAO_GO) > 0,
)

print()
if failed_labels:
    print(f'ĐỎ {len(failed_labels)} mục: ' + '; '.join(failed_labels))
else:
    print('XANH: tất cả đều đạt')
sys.exit(1 if failed_labels else 0)
