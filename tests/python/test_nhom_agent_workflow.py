"""Grouping for AGENTS and WORKFLOWS, the same way skills have long been grouped.

    python tests/run.py nhom_agent_workflow      (NO network)

Why: after a few months a brain holds dozens of agents and workflows, and both
pages were a single flat list searched by eye. Skills already had a `group` field
and a group column; this opens the same mechanism to the other two kinds.

Three things worth guarding, because all three break SILENTLY:

1. ONE field for all three kinds. If agents called it `category` while skills call it `group`,
   the Studio page, the `Naota/index.md` index and the AI creating capabilities by itself would
   read the same thing differently, and no error would ever show.

2. OLD files (written before this change) have no `group`. They must fall into "Chung", not
   vanish from the list; the owner would only notice when an agent was nowhere to be found.

3. OLD clients do not send `group` when saving. The server fills in "Chung" itself instead of
   letting `group: None` sprout in the frontmatter."""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-nhom-state-'))

import main  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

failed_labels = []


def expect(label, passed, note=''):
    detail = ('  [' + str(note) + ']') if note and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + detail)
    if not passed:
        failed_labels.append(label)


main.cfgmod.gate_active = lambda: False  # keep real auth out of the test
# base_url has to be an IP: with the sign-in gate off, web_security pins the Host header
# against DNS rebinding, and TestClient's default "testserver" is not on the allow-list.
client = TestClient(main.app, base_url='http://127.0.0.1')
BRAIN = tempfile.mkdtemp(prefix='naota-nhom-brain-')
DEFAULT_GROUP = main.NHOM_MAC_DINH


def frontmatter(relative_path):
    return main._read_md(Path(BRAIN) / relative_path)[0]


def save(kind, **form):
    """POST /agents or /workflows and return (response, stored frontmatter, slug). The
    slug comes from the response rather than a guess, because agent/workflow _slugify KEEPS
    Vietnamese diacritics."""
    response = client.post('/' + kind, data=dict(form, brain=BRAIN))
    slug = (response.json() or {}).get('slug', '')
    return response, frontmatter(f'{kind}/{slug}.md'), slug


def saved_ok(response):
    return response.status_code == 200 and response.json().get('ok')


EMAIL_AGENT = {'name': 'Viet email', 'role': 'Soạn email chăm khách'}

# ---- 1. Saving through the form: the group lands in frontmatter, none means "Chung" ----
response, meta, email_slug = save('agents', **EMAIL_AGENT, group='Marketing')
expect('POST /agents nhận nhóm', saved_ok(response), response.text[:120])
expect('agent: nhóm ghi vào frontmatter', meta.get('group') == 'Marketing', meta)

# Agents use tags now: a new agent that sends nothing gets NO tag yet (`tags: []`), not a
# fake "Chung" label written into the file.
_, meta, _ = save('agents', name='Khong nhom', role='x')
expect(
    "agent: không gửi nhóm hay tag → chưa gắn tag, không ghi 'Chung' giả",
    meta.get('tags') == [] and 'group' not in meta,
    meta,
)

_, meta, _ = save('agents', name='Nhom thua dau cach', role='x', group='  Bán hàng  ')
expect(
    "agent: nhóm được cắt khoảng trắng thừa (khỏi đẻ 'Bán hàng ' song song)",
    meta.get('group') == 'Bán hàng',
    meta,
)

_, meta, _ = save('agents', name='Nhom rong', role='x', group='   ')
expect(
    'agent: nhóm toàn khoảng trắng → chưa gắn tag',
    meta.get('tags') == [] and 'group' not in meta,
    meta,
)

response, meta, research_slug = save(
    'workflows', name='Nghien cuu roi viet', description='hai bước', steps='[]', group='Nội dung'
)
expect('POST /workflows nhận nhóm', saved_ok(response), response.text[:120])
expect('workflow: nhóm ghi vào frontmatter', meta.get('group') == 'Nội dung', meta)

_, meta, _ = save('workflows', name='Chuoi cu', steps='[]')
expect(
    "workflow: client cũ không gửi group → 'Chung'",
    meta.get('group') == DEFAULT_GROUP,
    meta,
)

# ---- 2. Listing: OLD files without a group must still be listed ----
main._write_md(
    Path(BRAIN) / 'agents' / 'agent-cu.md',
    {'type': 'agent', 'name': 'Agent đời cũ', 'role': 'viết'},
    'prompt cũ',
)
main._write_md(
    Path(BRAIN) / 'workflows' / 'wf-cu.md',
    {'type': 'workflow', 'name': 'Chuỗi đời cũ', 'status': 'off', 'steps': []},
    '',
)

agents_by_slug = {agent['slug']: agent for agent in main.agents_index(BRAIN)}
workflows_by_slug = {flow['slug']: flow for flow in main.workflows_index(BRAIN)}
expect('agents_index trả về nhóm', agents_by_slug[email_slug]['group'] == 'Marketing')
expect(
    "agents_index: file cũ chưa có group vẫn hiện, rơi vào 'Chung'",
    agents_by_slug.get('agent-cu', {}).get('group') == DEFAULT_GROUP,
)
expect('workflows_index trả về nhóm', workflows_by_slug[research_slug]['group'] == 'Nội dung')
expect(
    "workflows_index: file cũ chưa có group vẫn hiện, rơi vào 'Chung'",
    workflows_by_slug.get('wf-cu', {}).get('group') == DEFAULT_GROUP,
)

listed_agents = client.get(f'/agents?brain={BRAIN}').json()['agents']
expect(
    'GET /agents trả kèm group (trang Studio dựng cột nhóm từ đây)',
    all('group' in agent for agent in listed_agents),
)
listed_workflows = client.get(f'/workflows?brain={BRAIN}').json()['workflows']
expect('GET /workflows trả kèm group', all('group' in flow for flow in listed_workflows))

# Edit an agent and save again: the group survives when the form sends the same group.
_, meta, _ = save('agents', **EMAIL_AGENT, group='Marketing', slug=email_slug)
expect('agent: lưu lại lần hai không làm mất nhóm', meta.get('group') == 'Marketing', meta)

# ---- 3. The Naota/index.md index groups all three kinds ----
capabilities = main._gather_capabilities(BRAIN)
expect(
    'caps: agent mang theo tag',
    all(isinstance(agent.get('tags'), list) for agent in capabilities['agents']),
)
expect(
    'caps: workflow mang theo nhóm',
    all('group' in flow for flow in capabilities['workflows']),
)

index_md = main._render_naota_index(capabilities)
# Agents with several tags are not split under headings (an agent with two tags would show
# twice); the tags go on the agent's own line instead.
agents_section = index_md.split('## Agents', 1)[1].split('\n## Skills', 1)[0]
expect(
    'index: agent ghi tag trên dòng, không chia tiêu đề theo nhóm',
    'tags: Marketing' in agents_section and '### ' not in agents_section,
    index_md[:600],
)
expect('index: có tiêu đề nhóm của workflow', '### Nội dung' in index_md)
expect('index: agent nhóm Chung vẫn được liệt kê', 'agent-cu' in index_md)

# A brain with ONE group gets no pointless extra heading level.
single_group = {
    'agents': [
        {
            'slug': 'a',
            'name': 'A',
            'role': 'r',
            'model': '',
            'skills': [],
            'group': DEFAULT_GROUP,
        }
    ],
    'skills': [],
    'workflows': [],
    'loops': [],
    'plugins': [],
}
expect(
    'index: chỉ một nhóm thì không chèn tiêu đề nhóm thừa',
    '### Chung' not in main._render_naota_index(single_group),
)

# ---- 3b. Saving WITHOUT `group` keeps the group already there ----
# The assistant editor dropped the group box, so every Save posts the form without it. The
# server's old default was "Chung", meaning one click on Save silently threw the assistant
# out of its group, the kind of breakage nobody traces back.
_, meta, _ = save('agents', **EMAIL_AGENT, slug=email_slug)
expect(
    'agent: lưu mà không gửi group thì giữ nguyên nhóm cũ',
    meta.get('group') == 'Marketing',
    meta,
)

# ---- 4. UI wiring: THREE pages share ONE group frame ----
# Three copies of the frame drift apart at the first edit (the lesson of the skill picker in
# the Agent editor, see tests/js/test_chon_skill_va_phan_trang.js).
studio_js = (ROOT / 'dashboard' / 'studio.js').read_text(encoding='utf-8')
expect(
    'UI: có khung nhóm dùng chung',
    'function groupFrameHtml(' in studio_js and 'function filterByGroup(' in studio_js,
)
for page, search_id in (('workflows', 'wfSearch'), ('agents', 'agSearch'), ('skills', 'skSearch')):
    expect(f'UI: trang {page} dùng khung nhóm chung', f"searchId: '{search_id}'" in studio_js)
# The Agent form NO longer has a group box (grouping now lives only in the left group bar of
# the Partners page). It no longer sends `group`, so the server has to KEEP the current
# group, see 3b above.
expect(
    'UI: form Agent không còn ô nhóm',
    '#agGroupSel' not in studio_js and '#agGroup"' not in studio_js and "#agGroup'" not in studio_js,
)
expect(
    'UI: form Workflow gửi kèm nhóm',
    "box.querySelector('#wfGroup')" in studio_js
    and 'group: fields.group.trim() || DEFAULT_GROUP' in studio_js,
)

if failed_labels:
    print(f'\nFAIL {len(failed_labels)} muc: ' + ', '.join(failed_labels))
    sys.exit(1)
print('\nOK - test_nhom_agent_workflow: tat ca pass')
