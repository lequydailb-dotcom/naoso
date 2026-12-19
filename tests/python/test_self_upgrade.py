"""Naota improving itself when the owner asks (2026-11-15): server/self_upgrade.py and the
bundled `naota_improve` tool.

Run alone: python tests/run.py self_upgrade -v

The owner's words were "khi anh yêu cầu nó cải tiến thì nó cũng có thể thay đổi được chính nó
và cải tiến toàn bộ hệ thống được": the brain and Naota's own code are both in scope. Covered
below, with no model and no network:
- Who may change things: only a turn the owner started. Auto's wake-ups, customer-facing bots
  and runs without a turn are refused.
- What may change: the brain's own definitions (agents, skills, workflows, loops, memory, its
  CLAUDE.md). Plugins, hidden folders, the learning switch and anything outside the brain are
  off limits.
- Safety net: each save keeps a numbered backup. Undo puts it back (a file that was created is
  deleted), an undo can itself be undone, and a file touched again after the change has its
  current text kept by the undo.
- A definition that would stop loading is refused (missing frontmatter, a skill description
  longer than 1,024 characters).
- Naota's source: attached beside the chat's other repos only where this install can push to
  the official repo. Anywhere else (no write access, GitHub not linked) nothing is cloned and
  op=report hands back a prefilled issue link.
- Update: refused while no newer release exists; otherwise the Update button's path runs once
  the turn is over.
- The hub shows the tool to the owner only, and source and update need Full access.
"""

from _paths import ROOT  # noqa: E402
import asyncio
import importlib.util
import os
import re
from pathlib import Path
from tempfile import mkdtemp
from urllib.parse import parse_qs, urlparse

os.environ['NAOTA_STATE_DIR'] = mkdtemp(prefix='naota-self-upgrade-')

import mcp_hub  # noqa: E402
import plugins_host  # noqa: E402
import self_upgrade as SU  # noqa: E402
import turn_context  # noqa: E402

failures = []


def check(label, passed, detail=''):
    note = f'  {str(detail)[:500]}' if detail and not passed else ''
    print(f'{"ok  " if passed else "FAIL"} {label}{note}')
    if not passed:
        failures.append(label)


def refusal(func, *args, **kwargs):
    """The ImproveError text when func refuses, or '' when it goes through."""
    message = ''
    try:
        func(*args, **kwargs)
    except SU.ImproveError as exc:
        message = str(exc)
    return message


BRAIN = Path(mkdtemp(prefix='naota-self-upgrade-brain-'))
for folder in ('agents', 'plugins/x', 'memory'):
    (BRAIN / folder).mkdir(parents=True)
AGENT = '---\nname: Lan\nrole: Trợ lý chạy bộ\n---\nBạn là Lan.\n'
LAN = BRAIN / 'agents' / 'lan.md'
LAN.write_text(AGENT, encoding='utf-8')
OUTSIDE = Path(mkdtemp(prefix='naota-self-upgrade-out-'))
root = str(BRAIN)
SKILL_FILE = BRAIN / 'skills' / 'viet-email' / 'SKILL.md'
MEMORY_FILE = BRAIN / 'memory' / 'agents' / 'lan' / 'MEMORY.md'


def lan_text():
    return LAN.read_text(encoding='utf-8')


# Part 1: which turns count as the owner asking
check('chủ trên dashboard: được', SU.owner_turn({'kenh': 'dashboard', 'la_chu': True}))
check(
    'việc Kanban hay nhắc hẹn chủ đã giao: được',
    SU.owner_turn({'kenh': 'kanban'}) and SU.owner_turn({'kenh': 'reminder'}),
)
check('lượt tự thức của Auto: không', not SU.owner_turn({'kenh': 'pulse', 'chat_id': 'web:s'}))
check('bot nói với khách: không', not SU.owner_turn({'kenh': 'zalo', 'la_chu': False}))
check(
    'không có lượt (loop, engine không mang khoá): không',
    not SU.owner_turn(None) and not SU.owner_turn({}),
)


# Part 2: which files are inside the editable area
def zone_of(path):
    try:
        return SU.resolve(root, path)[2]
    except SU.ImproveError as exc:
        return f'ERR {exc}'


for path, kind in (
    ('agents/lan.md', 'agent'),
    ('skills/viet-email/SKILL.md', 'skill'),
    ('workflows/bao-cao.md', 'workflow'),
    ('Naota/loops/quet-don.md', 'loop'),
    ('memory/agents/lan/MEMORY.md', 'memory'),
    ('CLAUDE.md', 'brain_rules'),
    (str(LAN), 'agent'),
):
    shown = Path(path).name if os.path.isabs(path) else path
    zone = zone_of(path)
    check(f'vùng được sửa: {shown} -> {kind}', zone == kind, zone)
for path in (
    'plugins/x/plugin.py',
    '.claude/settings.json',
    'agents/.hidden.md',
    'memory/learning.json',
    'memory/forgotten.json',
    '../ngoai.md',
    str(OUTSIDE / 'a.md'),
    'settings.json',
    'agents',
):
    check(f'không được sửa: {path}', bool(refusal(SU.resolve, root, path)))

# Part 3: save, backup, undo
new_agent = AGENT.replace('Bạn là Lan.', 'Bạn là Lan. Luôn nhắc lấy BIB trước ngày chạy.')
first = SU.save(
    root, 'agents/lan.md', content=new_agent, reason='Chủ bảo nhắc BIB', actor='dashboard', now=1000
)
check(
    'lưu: ghi file mới, có mã thay đổi và diff',
    lan_text() == new_agent
    and (first['id'], first['added'], first['removed']) == (1, 1, 1)
    and '+Bạn là Lan. Luôn nhắc' in first['diff'],
    first,
)
check(
    'lưu không đổi gì: không ghi thay đổi',
    SU.save(root, 'agents/lan.md', content=new_agent).get('unchanged'),
)
second = SU.save(
    root,
    'agents/lan.md',
    edits=[{'old': 'Luôn nhắc lấy BIB', 'new': 'Luôn nhắc lấy BIB và gửi xe'}],
)
check('sửa theo đoạn (edits)', 'lấy BIB và gửi xe' in lan_text() and second['id'] == 2, second)
missing_old = refusal(SU.save, root, 'agents/lan.md', edits=[{'old': 'không có', 'new': 'x'}])
repeated_old = refusal(SU.save, root, 'agents/lan.md', edits=[{'old': '-', 'new': 'x'}])
check(
    'edits: đoạn old không có hay có nhiều lần thì từ chối',
    bool(missing_old) and bool(repeated_old),
)
check(
    'content và edits cùng lúc: từ chối',
    bool(refusal(SU.save, root, 'agents/lan.md', content='x', edits=[{'old': 'a', 'new': 'b'}])),
)
check(
    'file định nghĩa mất frontmatter: từ chối, file giữ nguyên',
    bool(refusal(SU.save, root, 'agents/lan.md', content='Chỉ còn chữ'))
    and 'lấy BIB và gửi xe' in lan_text(),
)
too_long = '---\nname: Viết email\ndescription: ' + 'x' * 1025 + '\n---\nThân\n'
check(
    'skill: description over 1,024 characters is refused',
    '1024' in refusal(SU.save, root, 'skills/viet-email/SKILL.md', content=too_long),
)
skill_change = SU.save(
    root,
    'skills/viet-email/SKILL.md',
    content='---\nname: Viết email\ndescription: Viết email ngắn\n---\nThân\n',
)
check(
    'skill mới: tạo file, đánh dấu tạo mới',
    skill_change['created'] and SKILL_FILE.is_file(),
    skill_change,
)
check('nội dung rỗng bị từ chối', bool(refusal(SU.save, root, 'memory/x.md', content='   ')))

undo_second = SU.undo(root, second['id'], actor='dashboard')
check(
    'hoàn tác: về đúng bản trước',
    lan_text() == new_agent and undo_second['undo_of'] == second['id'],
    undo_second,
)
check(
    'hoàn tác hai lần cùng một thay đổi: từ chối',
    'đã được hoàn tác' in refusal(SU.undo, root, second['id'])
    or 'already undone' in refusal(SU.undo, root, second['id']),
)
redo = SU.undo(root, undo_second['id'])
check('hoàn tác chính lần hoàn tác: lấy lại bản đã sửa', 'lấy BIB và gửi xe' in lan_text(), redo)
undo_skill = SU.undo(root, skill_change['id'])
check('hoàn tác file đã tạo: xoá file', not SKILL_FILE.exists() and undo_skill['removed_file'])
memory_change = SU.save(root, 'memory/agents/lan/MEMORY.md', content='# Bộ nhớ\n- A\n')
MEMORY_FILE.write_text('# Bộ nhớ\n- A\n- B tự thêm sau\n', encoding='utf-8')
undo_memory = SU.undo(root, memory_change['id'])
check(
    'file bị sửa thêm sau thay đổi: vẫn hoàn tác, có ghi chú và bản hiện tại hoàn tác lại được',
    undo_memory.get('note') and not MEMORY_FILE.exists(),
    undo_memory,
)
SU.undo(root, undo_memory['id'])
check(
    'hoàn tác lần đó: lấy lại cả dòng tự thêm sau',
    'B tự thêm sau' in MEMORY_FILE.read_text(encoding='utf-8'),
)
recent = SU.history(root, 3)
ids = [row['id'] for row in recent]
check('lịch sử: mới nhất trước', ids == sorted(ids, reverse=True) and len(recent) == 3, recent)
check(
    'mã thay đổi lạ: báo rõ',
    bool(refusal(SU.undo, root, 999)) and bool(refusal(SU.undo, root, 'abc')),
)

# A system skill can be edited when the owner says so, with a note about what that means.
import system_sync  # noqa: E402

real_is_system = system_sync.is_system_skill
system_sync.is_system_skill = lambda slug: slug == 'naota-builder'
try:
    system_change = SU.save(
        root,
        'skills/naota-builder/SKILL.md',
        content='---\nname: B\ndescription: Dựng năng lực\n---\nx\n',
    )
finally:
    system_sync.is_system_skill = real_is_system
check(
    'skill hệ thống: sửa được, kèm ghi chú không còn tự cập nhật theo app',
    'note' in system_change,
    system_change,
)

# Part 4: Naota's own source code, with the GitHub side faked
import github_repos  # noqa: E402
from github_api import GitHubError  # noqa: E402

fake_gh = {
    'connected': True,
    'repos': [{'full_name': 'acme/shop'}],
    'attach': [],
    'meta': {'permissions': {'push': True}},
}
real_gh = {
    name: getattr(github_repos, name) for name in ('status', 'session_repos', 'attach', 'client')
}


class FakeGitHub:
    def repo(self, full_name):
        fake_gh.setdefault('asked', []).append(full_name)
        answer = fake_gh['meta']
        if isinstance(answer, Exception):
            raise answer
        return answer


def fake_session_repos(sid, brain=''):
    return [
        {**repo, 'worktree': f"/wt/{repo['full_name']}", 'branch': 'naota/abc', 'can_push': True}
        for repo in fake_gh['repos']
    ]


def fake_attach(sid, brain, brain_root, names):
    fake_gh['attach'].append((sid, brain, brain_root, list(names)))
    fake_gh['repos'] = [{'full_name': name} for name in names]
    return {}


github_repos.status = lambda: {'connected': fake_gh['connected'], 'has_git': True}
github_repos.session_repos = fake_session_repos
github_repos.attach = fake_attach
github_repos.client = FakeGitHub
try:
    result = SU.attach_source('s1', root)
    check(
        'máy có quyền ghi repo gốc: gắn, giữ repo cũ của chat, thêm repo chính thức',
        fake_gh['attach'] == [('s1', root, root, ['acme/shop', SU.SOURCE_REPO])]
        and result['attached']['full_name'] == SU.SOURCE_REPO
        and fake_gh['asked'] == [SU.SOURCE_REPO],
        fake_gh,
    )
    SU.attach_source('s1', root)
    check('gắn lần hai: không gắn lại', len(fake_gh['attach']) == 1)
    check('không rõ khung chat: từ chối', bool(refusal(SU.attach_source, '', root)))

    # 20/11/2026: one install (GitHub account novagengroup) cloned the official repo, changed it
    # and then could not push. With no write access nothing is cloned or attached any more, and
    # the model is pointed at op=report instead.
    for label, meta in (
        ('push false', {'permissions': {'push': False, 'pull': True}}),
        ('GitHub không trả permissions', {'full_name': SU.SOURCE_REPO}),
        ('404', GitHubError(404, 'Not Found')),
        ('403', GitHubError(403, 'Forbidden')),
    ):
        fake_gh.update(meta=meta, repos=[{'full_name': 'acme/shop'}], attach=[])
        result = SU.attach_source('s3', root)
        check(
            f'không có quyền ghi ({label}): không gắn, không clone, chuyển sang báo lỗi',
            result.get('report') is True and result['attached'] is None and fake_gh['attach'] == [],
            result,
        )
    fake_gh.update(connected=False, meta={'permissions': {'push': True}}, attach=[])
    result = SU.attach_source('s4', root)
    check(
        'GitHub chưa kết nối: không đòi token, chuyển sang báo lỗi',
        result.get('report') is True and fake_gh['attach'] == [] and not SU.can_write_source(),
        result,
    )
    fake_gh.update(connected=True, meta=GitHubError(502, 'Bad Gateway'))
    check(
        'GitHub trục trặc (502): báo thử lại, không đưa link báo lỗi cho người duy trì',
        'thử lại' in refusal(SU.attach_source, 's5', root).lower()
        or 'try again' in refusal(SU.attach_source, 's5', root),
    )
    fake_gh.update(meta=TimeoutError('timed out'))
    check('mất mạng: báo thử lại', bool(refusal(SU.attach_source, 's5', root)))
    fake_gh.update(meta={'permissions': {'push': False}}, repos=[])
    source_state = SU.source_status('s6', root)
    check(
        'trạng thái: nói máy này không ghi được repo gốc',
        source_state['can_write'] is False and source_state['attached'] is None,
        source_state,
    )
finally:
    for name, original in real_gh.items():
        setattr(github_repos, name, original)


# Part 5: the prefilled issue link for the developer
def query_of(link):
    return parse_qs(urlparse(link).query)


link = SU.report_url(
    'Zalo  ảnh lớn\nbị lỗi', 'Gửi ảnh 12 MB thì lỗi.\nCách tái hiện: ...', '0.606.1'
)
fields = query_of(link)
check(
    'link báo lỗi: mở trang tạo issue của repo gốc',
    link.startswith(f'https://github.com/{SU.SOURCE_REPO}/issues/new?'),
    link,
)
check(
    'link báo lỗi: tiêu đề một dòng, nội dung kèm phiên bản',
    fields['title'] == ['Zalo ảnh lớn bị lỗi']
    and fields['body'][0].startswith('Gửi ảnh 12 MB')
    and fields['body'][0].endswith('Naota v0.606.1'),
    fields,
)
long_link = SU.report_url('Lỗi dài', 'Dòng chẩn đoán dài. ' * 2000)
check(
    'nội dung quá dài: cắt cho vừa link, có ghi chú đã cắt',
    len(long_link) <= SU.REPORT_URL_MAX and 'cut to fit' in query_of(long_link)['body'][0],
    len(long_link),
)
check('thiếu tiêu đề: từ chối', bool(refusal(SU.report_url, '  ', 'nội dung')))

# Part 6: updating Naota itself
updates = {'start': 0, 'busy': [True, True, False]}


async def fake_start():
    updates['start'] += 1
    return {'ok': True, 'mode': 'native'}


def turn_still_running(chat_id):
    return updates['busy'].pop(0) if updates['busy'] else False


async def instant_sleep(_seconds):
    await asyncio.sleep(0)


async def version_pair(current, latest):
    return current, latest


async def update_story():
    SU.wire(
        start=fake_start,
        versions=lambda: version_pair('0.562.0', '0.562.0'),
        turn_busy=turn_still_running,
    )
    no_release = await SU.schedule_update('web:s1', sleep=instant_sleep)
    SU.wire(versions=lambda: version_pair('0.562.0', '0.563.0'))
    booked = await SU.schedule_update('web:s1', sleep=instant_sleep, poll_s=0.01)
    twice = await SU.schedule_update('web:s1', sleep=instant_sleep)
    await SU._UPDATE['task']
    return no_release, booked, twice


no_release, booked, twice = asyncio.run(update_story())
check(
    'chưa có bản mới hơn: không cập nhật, nói rõ chờ Release',
    not no_release['ok'] and 'Release' in no_release['error'] and updates['start'] in (0, 1),
    no_release,
)
check(
    'có bản mới: hẹn cập nhật, trả bản hiện tại và bản mới',
    booked['ok'] and booked['latest'] == '0.563.0',
    booked,
)
check('hẹn hai lần: không chạy đôi', twice.get('already') or twice.get('ok'), twice)
check(
    'cập nhật chạy SAU khi lượt chat kết thúc, đúng một lần',
    updates['start'] == 1 and updates['busy'] == [],
    updates,
)
check(
    'so phiên bản theo số',
    SU._newer('0.563.0', '0.562.9')
    and not SU._newer('0.562.0', '0.562.0')
    and SU._newer('1.0.0', '0.999.9'),
)

# Part 7: the naota_improve tool as engines see it
PLUGIN_DIR = ROOT / 'system/plugins/naota-improve'
loader = importlib.util.spec_from_file_location('naota_improve_plugin', PLUGIN_DIR / 'plugin.py')
plugin = importlib.util.module_from_spec(loader)
loader.loader.exec_module(plugin)
ctx = plugins_host.PluginContext('naota-improve', 'bundled', PLUGIN_DIR, root)
plugin.register(ctx)
tool = ctx._tools[0]
check('tool naota_improve đăng ký', tool['name'] == 'naota_improve')


def needs(op):
    return plugins_host._required_mode(tool, {'op': op})


check(
    'đọc trạng thái chạy ở mọi mức; sửa brain cần safe; mã nguồn và cập nhật chỉ Full',
    [needs(op) for op in ('status', 'save', 'source', 'update', 'report')]
    == ['readonly', 'safe', 'full', 'full', 'readonly']
    and not plugins_host._min_mode_ok(needs('save'), 'suggest'),
)
check('chỉ phiên của chủ thấy tool (bot khách không)', 'naota_improve' in mcp_hub.OWNER_ONLY_TOOLS)


def call(args, turn):
    bound = None if turn is None else turn_context.bind(turn)
    try:
        return asyncio.run(tool['handler'](args, ctx))
    finally:
        if bound is not None:
            turn_context.reset(bound)


original_lan = lan_text()
grown = {'op': 'save', 'path': 'agents/lan.md', 'content': original_lan + '\nThêm.\n'}
reply = call(grown, turn_context.make('pulse', chat_id='web:s1'))
check(
    'tool: lượt tự thức của Auto bị từ chối, file giữ nguyên',
    reply.startswith('ERROR') and 'CHỦ' in reply and lan_text() == original_lan,
    reply,
)
reply = call(grown, None)
check('tool: không có lượt thì cũng từ chối', reply.startswith('ERROR'), reply)
owner = turn_context.make(
    'dashboard',
    chat_id='s9',
    la_chu=True,
    session_id='s9',
    agent={'key': 'ag_1', 'slug': 'lan', 'config_version': 1},
)
reply = call(dict(grown, reason='Chủ bảo'), owner)
check(
    'tool: chủ yêu cầu thì lưu, trả mã hoàn tác và nhắc báo chủ',
    'op=undo id=' in reply and 'Thêm.' in lan_text(),
    reply,
)
latest_id = SU.history(root, 1)[0]['id']
reply = call({'op': 'undo', 'id': latest_id}, owner)
check('tool: hoàn tác', f'Đã hoàn tác #{latest_id}' in reply and lan_text() == original_lan, reply)
reply = call({'op': 'save', 'path': 'plugins/x/plugin.py', 'content': 'x'}, owner)
check(
    'tool: ngoài vùng thì báo lỗi rõ', reply.startswith('ERROR') and 'naota_plugin' in reply, reply
)
SU.wire(versions=lambda: version_pair('0.562.0', '0.562.0'))
reply = call({'op': 'status'}, owner)
check(
    'tool: trạng thái chỉ đúng file của chính trợ lý, thay đổi gần đây, phiên bản',
    'agents/lan.md' in reply and 'Thay đổi gần đây' in reply and 'v0.562.0' in reply,
    reply,
)
reply = call({'op': 'history'}, turn_context.make('pulse'))
check('tool: xem lịch sử không cần quyền chủ', reply.startswith('#'), reply)
reply = call({'op': 'update'}, turn_context.make('pulse'))
check(
    'tool: cập nhật từ lượt tự thức bị từ chối', reply.startswith('ERROR') and 'CHỦ' in reply, reply
)
reply = call({'op': 'update'}, owner)
check(
    'tool: chủ bảo cập nhật mà chưa có bản mới thì nói rõ',
    reply.startswith('ERROR') and 'Release' in reply,
    reply,
)

reply = call(
    {'op': 'report', 'title': 'Lỗi gửi ảnh Zalo', 'body': 'Ảnh 12 MB không gửi được.'},
    turn_context.make('pulse'),
)
check(
    'tool: op=report trả link issue điền sẵn, nói rõ chưa gửi gì',
    f'github.com/{SU.SOURCE_REPO}/issues/new?' in reply
    and 'nothing has been sent' in reply
    and 'Submit' in reply
    and 'v0.562.0' in reply.replace('%20', ' '),
    reply,
)
reply = call({'op': 'report', 'body': 'x'}, owner)
check('tool: op=report thiếu tiêu đề thì báo lỗi', reply.startswith('ERROR'), reply)
real_attach_source = SU.attach_source
SU.attach_source = lambda sid, root_: {'repo': SU.SOURCE_REPO, 'report': True, 'attached': None}
try:
    reply = call({'op': 'source'}, owner)
finally:
    SU.attach_source = real_attach_source
check(
    'tool: op=source trên máy không ghi được: dặn không sửa code, chuyển sang op=report',
    'do NOT edit' in reply and 'op=report' in reply and 'Not attached' in reply,
    reply,
)

# Part 8: the wiring in main.py, the prompts, and no long dashes in the new files
main_text = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
WIRE = (
    r'self_upgrade\.wire\(\s*start=_self_upgrade_start,\s*versions=_self_upgrade_versions,'
    r'\s*turn_busy=luot_dang_chay\.has_turn,?\s*\)'
)
check(
    'main: nối đường cập nhật của nút Cập nhật, phiên bản và lượt đang chạy',
    re.search(WIRE, main_text)
    and 'outcome = await _update_core()' in main_text
    and 'return await _update_core()' in main_text,
)
check(
    'prompt trợ lý: chủ bảo cải tiến thì dùng naota_improve, không ai bảo thì chỉ đề xuất',
    'CHỦ bảo cải tiến' in main_text and '`naota_improve`' in main_text,
)
project_rules = (ROOT / 'CLAUDE.md').read_text(encoding='utf-8')
core_role = (ROOT / 'system' / 'agents' / 'naota-core.md').read_text(encoding='utf-8')
check(
    'CLAUDE.md và vai Naota Core: cải tiến khi chủ yêu cầu qua naota_improve',
    '`naota_improve`' in project_rules and '`naota_improve`' in core_role,
)
for rel in (
    'server/self_upgrade.py',
    'system/plugins/naota-improve/plugin.py',
    'system/plugins/naota-improve/plugin.yaml',
):
    body = (ROOT / rel).read_text(encoding='utf-8')
    check(f'không ký tự gạch ngang dài: {rel}', '\u2014' not in body and '\u2013' not in body)

if not failures:
    print('\nTẤT CẢ OK')
else:
    print(f'\n{len(failures)} FAIL')
    raise SystemExit(1)
