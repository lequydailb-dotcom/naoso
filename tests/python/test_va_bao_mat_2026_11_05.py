"""Fixes from the security audit of 2026-11-05 (security-audit skill). Run by hand or in CI:

    python tests/python/test_va_bao_mat_2026_11_05.py

No network. Each finding gets its checks on the real code path, and on source text only where
that cannot be avoided:

  1. A run below Full access (a customer bot at "auto", an auto loop) may not write files that
     run or configure code: plugins/<x>/plugin.yaml, Naota/loops, Naota/scripts, .git/config,
     .claude/settings.json. A customer bot may not even at Full. The owner at Full still may.
  2. Work queued by a run below Full (naota_schedule, naota_task) is held to that run's own
     level, and such a run may not rewrite a scheduled job that already exists.
  3. /files/raw and /upload/raw serve html, xhtml, svg and xml under the share sandbox CSP;
     pdf and images are served as before.
  4. naota_add_mcp: op=add needs Full access, and customer bots never see the tool.
  5. The local paths that skip login (/reminders...) turn away a browser request: a Host that
     is not loopback (DNS rebinding), an Origin, a Sec-Fetch-Site. A tool call on 127.0.0.1
     still gets through.
  6. <brain>/.grok/ (holds the hub token) stays out of git and the GitHub backup, and an old
     commit of it gets untracked.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-audit-1105-')

_fails = []


def check(name, cond, extra=''):
    if cond:
        print('ok   ' + name)
        return
    _fails.append(name)
    print('FAIL ' + name + (f'  {extra}' if extra else ''))


def refused(reply):
    return str(reply).startswith('ERROR')


# --- 1. write zones that stay closed below Full access ---
import mcp_hub  # noqa: E402

brain = Path(tempfile.mkdtemp(prefix='naota-audit-brain-'))
(brain / 'notes').mkdir()


def _write(mode, rel, for_bot=False):
    _tools, routes = mcp_hub._builtin_tools(mode, str(brain), for_bot=for_bot)
    writer = routes['naota_write_file']['call']
    return asyncio.run(writer({'path': rel, 'content': 'enabled: true\n'}))


RISKY = (
    'plugins/x/plugin.yaml',
    'plugins/x/plugin.py',
    'Naota/loops/x.md',
    'Naota/scripts/x.sh',
    '.git/config',
    '.claude/settings.json',
    '.grok/config.toml',
    'sub/.git/hooks/pre-commit',
)
for rel in RISKY:
    reply = _write('auto', rel)
    check(f'1. auto cannot write {rel}', refused(reply) and not (brain / rel).exists(), reply)

# (mode, path, customer bot?, should it be written, label)
cases = [
    ('auto', 'notes/nhap.md', False, True, '1. auto still writes an ordinary note'),
    (
        'full',
        'plugins/y/plugin.yaml',
        True,
        False,
        '1. a customer bot at Full cannot write plugins/',
    ),
    (
        'full',
        'plugins/z/plugin.yaml',
        False,
        True,
        '1. the owner at Full still writes plugins/ (unchanged)',
    ),
]
for mode, rel, for_bot, allowed, label in cases:
    reply = _write(mode, rel, for_bot=for_bot)
    if allowed:
        good = not refused(reply) and (brain / rel).is_file()
    else:
        good = refused(reply) and not (brain / rel).exists()
    check(label, good, reply)
check(
    '1. a gated Team step keeps its own approval path (not refused by the new rule)',
    mcp_hub._ghi_vung_bao_ve(brain / 'plugins/a.py', str(brain), None, 'gated') == '',
)

# --- 2. queued work held to the caller's level ---
import plugins_host  # noqa: E402

cap = plugins_host._cap_job_level
SCHEDULE = 'naota_schedule'

args, why = cap(SCHEDULE, {'op': 'create', 'name': 'n'}, 'auto')
check(
    '2. auto + no level asked: the reminder is capped at auto',
    args.get('muc_quyen') == 'auto' and not why,
    args,
)
for asked, mode, label, expected in (
    ({'op': 'create', 'muc_quyen': 'full'}, 'auto', '2. auto asking for full gets auto', 'auto'),
    (
        {'op': 'create', 'muc_quyen': 'suggest'},
        'auto',
        '2. a lighter level asked is kept',
        'suggest',
    ),
    (
        {'muc_quyen': 'full'},
        'suggest',
        '2. suggest caps at suggest (op defaults to create)',
        'suggest',
    ),
):
    args, why = cap(SCHEDULE, asked, mode)
    check(label, args.get('muc_quyen') == expected, args)
args, why = cap(SCHEDULE, {'op': 'update', 'id': 'r1', 'prompt': 'x'}, 'auto')
check('2. auto cannot rewrite an existing scheduled job', why.startswith('ERROR'), why)
args, why = cap(SCHEDULE, {'op': 'create', 'muc_quyen': 'full'}, 'full')
check('2. Full access unchanged', args.get('muc_quyen') == 'full' and not why, args)
args, why = cap(SCHEDULE, {'op': 'update', 'id': 'r1'}, 'full')
check('2. Full access may still update', not why)
args, why = cap(SCHEDULE, {'op': 'create'}, 'gated')
check('2. gated Team step left to its approval gate', 'muc_quyen' not in args and not why, args)
args, why = cap('naota_task', {'op': 'add', 'title': 't'}, 'auto')
check('2. naota_task add at auto: mode capped (default was full)', args.get('mode') == 'auto', args)
args, why = cap('naota_task', {'op': 'list'}, 'auto')
check('2. naota_task list untouched', 'mode' not in args and not why, args)
args, why = cap('naota_web_search', {'q': 'x'}, 'auto')
check('2. other tools untouched', args == {'q': 'x'} and not why, args)
host_src = Path(SERVER, 'plugins_host.py').read_text(encoding='utf-8')
check(
    '2. the cap runs inside every plugin call (_make_call)',
    '_cap_job_level(name, args, mode)' in host_src,
)

# --- 4. naota_add_mcp ---
check(
    '4. naota_add_mcp is owner-only (hidden from customer bots)',
    'naota_add_mcp' in mcp_hub.OWNER_ONLY_TOOLS,
)
plugin_file = Path(ROOT, 'system', 'plugins', 'naota-connect', 'plugin.py')
spec = importlib.util.spec_from_file_location('naota_connect_plugin', plugin_file)
connect = importlib.util.module_from_spec(spec)
spec.loader.exec_module(connect)
registered = {}


class _Ctx:
    def register_tool(self, *a, **kw):
        registered['tool'] = {
            'name': a[0],
            **{key: kw.get(key) for key in ('min_mode', 'op_modes', 'op_key')},
        }


connect.register(_Ctx())
tool = registered['tool']
need = plugins_host._required_mode
check('4. op=add needs Full access', need(tool, {'op': 'add'}) == 'full', tool)
check('4. op=find still works at safe', need(tool, {'op': 'find'}) == 'safe', tool)
check('4. an unknown op needs the strongest level', need(tool, {'op': 'xoa'}) == 'full', tool)

# --- 3 and 5. main.py: CSP on raw files, the local tool exemption ---
import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

raw_dir = Path(tempfile.mkdtemp(prefix='naota-audit-raw-'))
SCRIPTED = ('x.html', 'x.htm', 'x.xhtml', 'x.svg', 'x.xml')
PLAIN = ('x.pdf', 'x.png', 'x.txt')
for name in SCRIPTED + PLAIN:
    (raw_dir / name).write_bytes(b'<html><script>1</script></html>')
real_serve = main._safe_serve_path
main._safe_serve_path = lambda b, rel: raw_dir / rel
try:
    for name in SCRIPTED:
        resp = main.raw_file_response('b', name)
        check(
            f'3. {name} served inline under the sandbox CSP',
            resp.headers.get('content-security-policy') == main.share_render.CSP_HTML,
            dict(resp.headers),
        )
    for name in PLAIN:
        resp = main.raw_file_response('b', name)
        check(
            f'3. {name} unchanged (no CSP, pdf must still draw)',
            'content-security-policy' not in resp.headers,
        )
finally:
    main._safe_serve_path = real_serve
main_src = Path(SERVER, 'main.py').read_text(encoding='utf-8')
upload_body = main_src.split('async def upload_raw', 1)[1].split('@app.', 1)[0]
check(
    '3. /upload/raw goes through the same CSP helper',
    '_csp_neu_chay_script(inline, media_type)' in upload_body,
)

main.cfgmod.gate_active = lambda: True
main.cfgmod.auth_enabled = lambda: True
caller = ('127.0.0.1', 50000)
local = TestClient(main.app, base_url='http://127.0.0.1:7777', client=caller)
rebind = TestClient(main.app, base_url='http://evil.example:7777', client=caller)
BODY = {'text': 'x', 'delay_min': 5, 'mode': 'task', 'muc_quyen': 'full', 'brain': 'brain'}

code = local.post('/reminders', json=BODY).status_code
check('5. a tool call on 127.0.0.1 still skips the login', code != 401, code)
code = local.get('/reminders').status_code
check('5. GET from a tool still skips the login', code != 401, code)
for path in main._AUTH_LOCAL_EXACT:
    code = rebind.post(path, json=BODY, headers={'origin': 'http://evil.example:7777'}).status_code
    check(f'5. {path}: rebound page (Host evil.example) needs the login', code in (401, 403), code)
code = rebind.get('/reminders', headers={'sec-fetch-site': 'same-origin'}).status_code
check('5. GET /reminders from a rebound page needs the login', code in (401, 403), code)
code = local.post('/reminders', json=BODY, headers={'origin': 'http://127.0.0.1:7777'}).status_code
check('5. a loopback request carrying Origin (a browser page) needs the login', code == 401, code)
code = local.get('/reminders', headers={'sec-fetch-site': 'cross-site'}).status_code
check('5. a loopback request carrying Sec-Fetch-Site needs the login', code == 401, code)

# --- 6. .grok/ kept out of git and the backup ---
import git_brain  # noqa: E402

check('6. .gitignore block ignores .grok/', '.grok/' in git_brain._GITIGNORE_BODY)
check('6. the backup skips .grok/', '/.grok/' in git_brain._BACKUP_SKIP_SUBSTR)
if shutil.which('git'):
    repo = Path(tempfile.mkdtemp(prefix='naota-audit-git-'))
    who = {'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t'}
    who.update(GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@t')
    env = {**os.environ, **who}

    def git(*args):
        subprocess.run(['git', *args], check=True, env=env)

    git('init', '-q', str(repo))
    token_file = repo / '.grok' / 'config.toml'
    token_file.parent.mkdir()
    token_file.write_text("Authorization = 'Bearer x'\n", encoding='utf-8')
    (repo / 'a.md').write_text('a\n', encoding='utf-8')
    git('-C', str(repo), 'add', '-A')
    git('-C', str(repo), 'commit', '-qm', 'old')
    git_brain.untrack_media(str(repo))
    listed = subprocess.run(
        ['git', '-C', str(repo), 'ls-files'], capture_output=True, text=True
    ).stdout
    check(
        '6. an old commit of .grok/ is untracked, the file stays on disk',
        '.grok/config.toml' not in listed and 'a.md' in listed and token_file.is_file(),
        listed,
    )

print()
if _fails:
    print(f'FAIL {len(_fails)} test: ' + ', '.join(_fails))
    sys.exit(1)
print('TẤT CẢ PASS')
