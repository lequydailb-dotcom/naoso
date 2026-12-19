"""The CLI channel: chat over HTTP, API tokens, and the output contract for a terminal.

    python tests/run.py cli_kenh

Four things are guarded here, ordered by how much damage they could do.

1. **A CLI turn must go through the VERY shell Telegram already uses.** That shell (`_tg_answer`)
   is the one place that matches the stored session, writes conversation memory, attaches the
   runtime trace and scores quality. A second shell would leave CLI turns missing from `/sessions`
   and from self-learning: the exact hole the Telegram branch once fell into, only this time with
   the warning in hand.

2. **A token is a NEW door into a server exposed to the Internet.** So: stored hashed, compared
   with compare_digest, dead the moment it is revoked, and never able to mint another token.

3. **The channel must reach all the way to the output contract.** Without a `cli` branch Naota
   answers with web markdown and the user gets a pile of pipe characters in the terminal.

4. **Unix rules for the CLI.** The answer goes to stdout, everything else to stderr. Break that
   and `naota "..." > ghi-chu.md` gets a spinner spliced into the note.
"""

from _paths import ROOT, SERVER, moi_duong_dan  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-cli-')

import config as cfg  # noqa: E402
import channel_context  # noqa: E402
import context_compiler  # noqa: E402
import main  # noqa: E402

failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


MAIN_SRC = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
CLI_DIR = ROOT / 'cli'


def cli_file(*parts):
    return (CLI_DIR.joinpath(*parts)).read_text(encoding='utf-8')


# 1. Chat over HTTP reuses the Telegram shell.

# moi_duong_dan walks nested routers: reading app.routes directly raises AttributeError from
# fastapi 0.141 on (the _IncludedRouter wrapper has no .path). See _paths.moi_route().
routes = moi_duong_dan(main.app)
check('a single-turn chat endpoint exists', '/chat' in routes)
check('a streaming chat endpoint exists', '/chat/stream' in routes)

# The most important canary in the file: both endpoints call _tg_answer with channel="cli" and
# have no core of their own.
# The call is matched without its closing parenthesis because /chat also passes its `agent`
# field through this same call (see the note on the next check).
check(
    'CANARY: a CLI turn goes through the shared shell, no second core',
    'out = await _tg_answer(\n        message,\n        meta={"chat_id": chat_key,' in MAIN_SRC
    and 'progress=progress,\n        channel="cli",' in MAIN_SRC,
)
# The closing parenthesis is left open on purpose: what matters is that the shell HAS a channel
# parameter, not that it may never grow another one (dedicated bots added `bot=None`).
check(
    'the shared shell takes a channel parameter',
    'async def _tg_answer(text, meta=None, progress=None, channel="telegram"' in MAIN_SRC,
)
check(
    'the runtime trace records the channel',
    'trace_key = conv_sid or f"{channel}:{chat_id}"' in MAIN_SRC
    and '_CONTEXT_RUNTIME.start_turn(trace_key, brain, channel)' in MAIN_SRC,
)
check(
    'quality scoring follows the channel too',
    '_record_quality_shadow(runtime_trace, text, answer_text, channel)' in MAIN_SRC,
)
# Raising telegram_running on a CLI turn would teach Naota the Telegram file-sending recipe while
# the asker sits at a terminal: it would promise to send a file nobody ever receives.
check(
    'CANARY: a CLI turn is not taught the Telegram file recipe',
    'telegram_running=(channel == "telegram")' in MAIN_SRC,
)

# Session keys carry a cli: prefix so they never clash with Telegram keys in the same map.
check('CLI session keys have their own prefix', main._cli_sess_key('abc') == 'cli:abc')
check('an empty session falls back to the default', main._cli_sess_key('') == 'cli:default')
# The key ends up in file and log names, so it is filtered: nothing typed can become a path.
check(
    'CANARY: session keys strip odd characters',
    main._cli_sess_key('../../etc/passwd') == 'cli:etcpasswd',
)
check('session keys have a length cap', len(main._cli_sess_key('x' * 500)) <= 68)

payload = main._cli_payload({'text': 'xong', 'files': ['/a/b.md'], 'ctx_path': 'fast'}, 'cli:t1')
check(
    'the reply payload carries text, session, files and route',
    payload['ok']
    and payload['text'] == 'xong'
    and payload['session'] == 'cli:t1'
    and payload['files'] == ['/a/b.md']
    and payload['ctx_path'] == 'fast',
)
# A STRING from the core means an error. Wrapping it as ok=true would make the CLI print the error
# to stdout and exit 0, and a calling script would believe all went well.
check(
    'CANARY: a string from the core is an error, never packaged as success',
    main._cli_payload('engine chết', 'cli:t1')['ok'] is False,
)


# 2. API tokens.
full_token = cfg.create_api_token('laptop', 'full')
check('a token can be created', full_token['token'].startswith(cfg.TOKEN_PREFIX))
check('the token is long enough not to be guessed', len(full_token['token']) >= 40)
listed = cfg.list_api_tokens()
check('the raw token is NOT exposed anywhere else', all('token' not in item for item in listed))
check('CANARY: the hash never leaves the disk', all('hash' not in item for item in listed))
check(
    'a prefix lets the user recognise which token is which',
    full_token['prefix'] and len(full_token['prefix']) <= 12,
)

on_disk = (cfg.STATE_DIR / '.api_tokens.json').read_text(encoding='utf-8')
check('CANARY: the raw token is NOT on disk', full_token['token'] not in on_disk)
check('only the hash is on disk', 'hash' in on_disk)

check('the right token gets in', bool(cfg.verify_api_token(full_token['token'], '/chat')))
rejected = ('nts_khonghopl', 'abc123', '')
check('a wrong token is refused', cfg.verify_api_token(rejected[0], '/chat') is None)
check('a string without the prefix is refused', cfg.verify_api_token(rejected[1], '/chat') is None)
check('an empty string is refused', cfg.verify_api_token(rejected[2], '/chat') is None)

chat_token = cfg.create_api_token('chỉ chat', 'chat')
check('chat scope reaches the chat route', bool(cfg.verify_api_token(chat_token['token'], '/chat')))
check('chat scope reaches /version', bool(cfg.verify_api_token(chat_token['token'], '/version')))
# An ALLOW list: any route not declared is refused. The opposite (a deny list) would expose every
# endpoint later added to the server to narrow tokens automatically.
check(
    'CANARY: chat scope CANNOT touch settings',
    cfg.verify_api_token(chat_token['token'], '/settings') is None,
)
check(
    'CANARY: chat scope CANNOT touch the token store',
    cfg.verify_api_token(chat_token['token'], '/auth/tokens') is None,
)

check('a token can be revoked', cfg.revoke_api_token(full_token['id']) is True)
check(
    'CANARY: a revoked token dies at once',
    cfg.verify_api_token(full_token['token'], '/chat') is None,
)
check('revoking an unknown id returns false', cfg.revoke_api_token('tok_khongco') is False)

# Comparison must be compare_digest over the hash. Plain string comparison bails out at the first
# differing character, and that timing gap is enough to guess a token one character at a time.
config_src = (ROOT / 'server' / 'config.py').read_text(encoding='utf-8')
check(
    'CANARY: tokens are compared with compare_digest, not ==',
    "secrets.compare_digest(str(entry.get('hash') or ''), digest)" in config_src,
)
check('hashing uses sha256', 'hashlib.sha256' in config_src)

# Brute-force blocking.
probing_ip = '203.0.113.9'
check('no failures yet, no ban', cfg.token_ip_banned(probing_ip) is False)
# Feed a REAL token here, not a short dummy. What keeps tokens out of the log is the [:12] cut in
# note_token_failure; a short dummy looks the same cut or uncut, so the test would be blind to the
# very thing it guards. A real attacker sends long tokens, not "nts_thu".
for _ in range(cfg._FAIL_MAX):
    cfg.note_token_failure(probing_ip, chat_token['token'])
check('CANARY: too many failures ban the IP', cfg.token_ip_banned(probing_ip) is True)
audit_log = (cfg.STATE_DIR / 'auth_audit.jsonl').read_text(encoding='utf-8')
check('an audit line is written so probing is visible', chat_token['token'][:12] in audit_log)
check(
    'CANARY: the log keeps only the prefix, NOT the raw token', chat_token['token'] not in audit_log
)

# Fences at the endpoint layer.
check(
    'CANARY: a token cannot mint another token',
    'Tạo token phải đăng nhập bằng trình duyệt' in MAIN_SRC,
)
check('the auth fence has a Bearer branch', '_token_ok(request, path)' in MAIN_SRC)
check('the ban is checked BEFORE hashing', 'if cfgmod.token_ip_banned(caller):' in MAIN_SRC)
# The token branch sits AFTER the cookie branch: the dashboard fires dozens of requests per page
# load, and making each one read the token file would cost it for something it never uses.
check(
    'the token branch comes after the cookie branch',
    MAIN_SRC.index('if not cfgmod.valid_session(cookie):', MAIN_SRC.index('async def _auth_guard'))
    < MAIN_SRC.index('if not _token_ok(request, path)'),
)


# 3. The cli channel reaches the output contract.
channel_block = channel_context.build_channel_block('cli', {'host': 'macbook'})
check('the channel block names the source', 'Naota CLI' in channel_block)
check('it names the machine so Naota knows who it is talking to', 'macbook' in channel_block)
check('CANARY: markdown tables are banned in a terminal', 'NEVER use tables' in channel_block)
check('CANARY: no embedded images, print the path', 'ABSOLUTE PATH' in channel_block)
# The web block teaches the "chat_id":"web:..." recipe; leaking it into the CLI would make Naota
# address the wrong recipient.
check('CANARY: nothing from the web channel recipe leaks in', 'web:' not in channel_block)

channel_contract = context_compiler.ContextCompiler._channel_contract('cli')
check('the output contract knows the cli channel', 'terminal' in channel_contract.lower())
check('the contract bans tables', 'Markdown' in channel_contract)
answer_contract = context_compiler.ContextCompiler._output_contract_text('cli')
check('the answer-style part knows the cli channel too', 'CLI' in answer_contract)


# 4. The CLI package: Unix rules and dependency rules.
check('the CLI package exists', (CLI_DIR / 'pyproject.toml').is_file())
pyproject = cli_file('pyproject.toml')
check('the installed command is called naota', 'naota = "naota_cli.__main__:main"' in pyproject)
# The package must install on a machine that never had Naota. Pulling in fastapi/uvicorn would make
# a user download a whole web framework just to type one question.
#
# Only the dependencies line is inspected, not the whole file: the pyproject's own explanation
# mentions the banned package names, so scanning everything would trip over that comment. This
# trap was hit once already.
dependency_line = ''
for line in pyproject.split('\n'):
    if line.strip().startswith('dependencies'):
        dependency_line = line
check('a dependency list is declared', bool(dependency_line))
for banned in ('fastapi', 'uvicorn', 'starlette', 'pydantic', 'rich'):
    check(f'CANARY: the CLI does not pull in {banned}', banned not in dependency_line)
check('httpx is the only dependency', dependency_line.strip() == 'dependencies = ["httpx>=0.24"]')

render_src = cli_file('naota_cli', 'render.py')
check('the answer goes to stdout', 'sys.stdout.write' in render_src)
check('status goes to stderr', 'sys.stderr.write' in render_src)
# A rule of survival: only tra_loi writes to stdout. One more writer and pipes get garbage.
check('CANARY: exactly ONE place writes to stdout', render_src.count('sys.stdout.write') == 1)
check('no colours when output goes into a pipe', 'isatty' in render_src)

commands_src = cli_file('naota_cli', 'commands.py')
check(
    'CANARY: unknown packets are skipped silently, never breaking the CLI',
    'Mọi `type` lạ: BỎ QUA im lặng' in commands_src,
)
check('errors exit non-zero', 'return 1' in commands_src)
check(
    'naota up says clearly it does NOT contain the server',
    'KHÔNG chứa server bên trong' in commands_src,
)

cli_config_src = cli_file('naota_cli', 'config.py')
check('CANARY: the config file holding the token is chmod 600', '0o600' in cli_config_src)
check('an environment variable overrides the file (for CI/Docker)', 'NAOTA_TOKEN' in cli_config_src)

# Run the REAL argument parser: `naota "question"` is the main path, no subcommand needed.
sys.path.insert(0, str(CLI_DIR))
import naota_cli.__main__ as cli_main  # noqa: E402

asked = {}
real_hoi = cli_main.cmd.hoi
cli_main.cmd.hoi = lambda args, cau, session='': asked.setdefault('cau', cau) or 0
try:
    cli_main.main(['doanh', 'thu', 'tuần', 'này'])
    check(
        'CANARY: typing the question straight away runs it, no subcommand needed',
        asked.get('cau') == 'doanh thu tuần này',
    )
    asked.clear()
    cli_main.main(['-q', 'hôm nay thế nào'])
    check('a flag before the question is still understood', asked.get('cau') == 'hôm nay thế nào')
finally:
    cli_main.cmd.hoi = real_hoi

# --agent <slug>: the turn runs as that agent of the brain. The option takes a value, so the slug
# must never leak into the question (the quick path used to keep only the words without "-").
parsed = {}
real_hoi, real_chat = cli_main.cmd.hoi, cli_main.cmd.chat


def record_hoi(args, cau, session=''):
    parsed.update(cau=cau, agent=getattr(args, 'agent', None))
    return 0


def record_chat(args):
    parsed.update(chat_agent=getattr(args, 'agent', None))
    return 0


def run_cli(argv):
    parsed.clear()
    cli_main.main(argv)


cli_main.cmd.hoi, cli_main.cmd.chat = record_hoi, record_chat
try:
    run_cli(['--agent', 'quick-check', 'kiểm tra merchant.example'])
    check(
        '--agent before the question: slug goes to the option, not into the question',
        parsed.get('agent') == 'quick-check' and parsed.get('cau') == 'kiểm tra merchant.example',
    )
    run_cli(['--brain', 'brain', 'hôm nay thế nào'])
    check(
        '--brain with a value that is also a command name still asks the question',
        parsed.get('cau') == 'hôm nay thế nào',
    )
    run_cli(['chat', '--agent', 'quick-check'])
    check('naota chat --agent <slug> keeps the agent', parsed.get('chat_agent') == 'quick-check')
    run_cli(['--agent', 'quick-check', 'chat'])
    check('naota --agent <slug> chat keeps the agent', parsed.get('chat_agent') == 'quick-check')
    run_cli(['hôm nay thế nào'])
    check('no --agent: the agent stays empty', not parsed.get('agent'))
finally:
    cli_main.cmd.hoi, cli_main.cmd.chat = real_hoi, real_chat


class RecordingClient:
    def __init__(self):
        self.sent = []

    def post(self, path, data):
        self.sent.append((path, dict(data)))
        return {'ok': True, 'text': '(fake answer)', 'files': []}


recorder = RecordingClient()
real_client = cli_main.cmd._client
cli_main.cmd._client = lambda args: recorder
try:
    for argv in (['-q', '--agent', 'quick-check'], ['-q']):
        cli_main.cmd.hoi(cli_main._parser().parse_args(argv), 'câu hỏi')
finally:
    cli_main.cmd._client = real_client
sent = recorder.sent
check(
    '--agent is sent as the `agent` form field of /chat',
    sent and sent[0][0] == '/chat' and sent[0][1].get('agent') == 'quick-check',
)
check(
    'without --agent no `agent` field is sent (a plain question is unchanged)',
    len(sent) == 2 and 'agent' not in sent[1][1],
)

print()
if failures:
    print(f'THẤT BẠI {len(failures)}: {failures}')
    sys.exit(1)
print('OK - test_cli_kenh: tất cả pass')
