"""A customer bot never acts as the owner's coding assistant and never reveals the server's folders.

    python tests/run.py bot_customer_isolation      (no model call: the engine is built, never run)

A personal-Zalo bot on Claude Code answered a customer's sticker plus "onew" with "what do you want
me to do in the install folder?". Its chat-only turn ran in the server's own folder (the install,
a git clone that holds Naota's CLAUDE.md), the SDK loaded every settings source, the customer's
words arrived unlabelled, and nothing checked the answer.
  1. a chat-only turn with no brain (the default level of a customer bot, also a title or a
     summary) runs in an empty folder of Naota's own and loads no settings
     (`setting_sources=[]`); the tool level does the same and has no Skill;
  2. a narrow bot turn carries "[Customer message]" under the clock line;
  3. an answer that names one of this server's folders is held back as a failed turn (not sent,
     the owner is told); a path on the customer's own computer (C:\\Users, %APPDATA%) still goes out.
"""

from _paths import SERVER  # noqa: E402  (also puts server/ on sys.path)
import os
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-bot-isolation-'))

import chatbot_runtime  # noqa: E402
import config  # noqa: E402
import main  # noqa: E402

failed = []


def check(label, passed, detail=''):
    suffix = f'  [{str(detail)[:300]}]' if not passed and detail else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failed.append(label)


def loaded_setting_sources(engine_instance):
    """The SDK options' setting_sources, or raises ImportError when the SDK is not installed."""
    return getattr(engine_instance._options(), 'setting_sources', None)


engines_built = []
original_engine = main.claude_engine
original_doc = main._claude_sub_doc


def recording_engine(*args, **kwargs):
    engines_built.append(original_engine(*args, **kwargs))
    return engines_built[-1]


main.claude_engine = recording_engine
main._claude_sub_doc = lambda cli, prompt, model: cli
try:
    customer_turn = [
        {'role': 'system', 'content': "You are the shop's assistant."},
        {'role': 'user', 'content': 'onew'},
    ]
    chat_only = main._claude_sub_stream('sonnet', customer_turn, tiet_kiem=True, tag='bot')
    empty_folder = main._bare_claude_cwd()
    check(
        "a chat-only turn with no brain runs in Naota's own empty folder, not the server's",
        chat_only.cwd == empty_folder
        and Path(empty_folder).parent == Path(config.STATE_DIR)
        and chat_only.cwd != os.getcwd(),
        chat_only.cwd,
    )
    check(
        'that folder holds no CLAUDE.md and is not a git repo',
        not (Path(empty_folder) / 'CLAUDE.md').exists()
        and not (Path(empty_folder) / '.git').exists(),
    )
    try:
        sources = loaded_setting_sources(chat_only)
        check('it loads no settings from disk', sources == [], sources)
    except ImportError:
        print('skip  setting_sources (claude-agent-sdk not installed here)')
    with_tools = main._claude_sub_stream_tools(
        'sonnet', customer_turn, brain='brain', tag='bot', mode='auto'
    )
    check(
        'the tool level runs in the same empty folder',
        with_tools.cwd == empty_folder,
        with_tools.cwd,
    )
    check(
        'the tool level has no Skill and no slash command',
        'Skill' in with_tools.disallowed_tools and 'SlashCommand' in with_tools.disallowed_tools,
    )
    with_sdk = True
    try:
        tool_sources = loaded_setting_sources(with_tools)
    except ImportError:
        with_sdk = False
    if with_sdk:
        check('the tool level loads no settings from disk', tool_sources == [])
    owner_turn = main._claude_sub_stream('sonnet', customer_turn, brain='brain', tag='chat')
    check(
        'an owner turn with a brain still runs inside that brain',
        owner_turn.cwd == main._brain_root('brain'),
        owner_turn.cwd,
    )
finally:
    main.claude_engine = original_engine
    main._claude_sub_doc = original_doc

# 2. The label.
main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
check(
    "a narrow bot turn labels the customer's words under the clock line",
    'clock = context_compiler.dong_ho_ngan() + "\\n" + chatbot_runtime.customer_label()'
    in main_source,
)
label_text = chatbot_runtime.customer_label().lower()
check(
    "the label says it is a customer's message", 'khách' in label_text or 'customer' in label_text
)

# 3. The guard.
leak = chatbot_runtime.leak_notice
install_folder = str(Path(SERVER).parent.resolve())
check(
    'an answer naming the install folder is held back',
    bool(leak(f'Bạn muốn mình làm gì trong `{install_folder}`?')),
)
check(
    'in Windows spelling too',
    bool(leak('Mở ' + install_folder.replace('/', '\\') + '\\server nhé')),
)
check(
    "the state folder and the bot's brain count",
    bool(leak(f'xem {config.STATE_DIR}/x'))
    and bool(leak('file /srv/brains/shop/notes.md', {'brain': '/srv/brains/shop'})),
)
check(
    "a path on the customer's own computer still goes out",
    leak('Anh mở %APPDATA%\\MuseGateway hoặc C:\\Users\\Ten\\Downloads nhé') == '',
)
check(
    'a word that merely contains the folder name is not a leak',
    leak('Xem https://example.com' + install_folder + 'x/page') == '',
)
check('a clean answer passes', leak('Dạ shop còn hàng ạ') == '')
check(
    "short folders every Docker install has (/app, /data) are not taken for this server's",
    leak('Anh chạy docker exec naota ls /data hoặc /app nhé', {'brain': '/data'}) == '',
)
runtime_source = (SERVER / 'chatbot_runtime.py').read_text(encoding='utf-8')
check(
    'the guard sits by the engine-notice gate, so a hit is a failed turn the owner hears about',
    "if isinstance(out, dict) and leak_notice(out.get('text'), cfg):" in runtime_source
    and runtime_source.index('leak_notice(out.get')
    > runtime_source.index("out = engine_notice(out.get('text'))"),
)

if failed:
    print(f'\nFAIL - test_bot_customer_isolation: {len(failed)}')
    raise SystemExit(1)
print('\nOK - test_bot_customer_isolation: all pass')
