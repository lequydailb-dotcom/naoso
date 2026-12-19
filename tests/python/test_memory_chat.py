"""The `naota_memory` tool: managing memories and assistant lessons by asking in chat.

Run with `python tests/python/test_memory_chat.py`.

The settings column no longer shows the memory list or the lesson lists, so deleting, editing
or taking back a memory happens in chat, on whichever engine is in use. The bundled plugin is
loaded through the real host (`main` wires up `memory_chat`); no model is called.
"""

import _paths  # noqa: F401  (puts server/ on sys.path)
import asyncio
import importlib.util
import json
import os
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-memchat-')
BRAIN = Path(tempfile.mkdtemp(prefix='naota-memchat-brain-'))
(BRAIN / 'agents').mkdir()
(BRAIN / 'agents' / 'viet-bai.md').write_text(
    '---\nname: Viết bài\nrole: Viết bài Facebook\n---\nViết ngắn.\n', encoding='utf-8'
)

import agent_lessons  # noqa: E402
import main  # noqa: E402
import mcp_hub  # noqa: E402
import memory_control  # noqa: E402
import memory_receipt  # noqa: E402

REPO = _paths.ROOT
PLUGIN_DIR = REPO / 'system' / 'plugins' / 'naota-memory'
failures = []


def check(label, passed, detail=''):
    line = ('ok   ' if passed else 'FAIL ') + label
    if detail and not passed:
        line += '  [' + str(detail)[:300] + ']'
    print(line)
    if not passed:
        failures.append(label)


def read(path):
    return Path(path).read_text(encoding='utf-8')


def write(path, text):
    Path(path).write_text(text, encoding='utf-8')


def has_no_dash(text):
    return '\u2014' not in text and '\u2013' not in text


class PluginHost:
    """The slice of the plugin context that naota-memory uses; tool registrations are kept."""

    registered = []

    def __init__(self, vault_root):
        self.vault_root = vault_root
        self.slug = 'naota-memory'

    def register_tool(self, *args, **options):
        PluginHost.registered.append((args, options))

    def register_hook(self, *args, **options):
        pass


plugin_spec = importlib.util.spec_from_file_location(
    'naota_memory_plugin', PLUGIN_DIR / 'plugin.py'
)
plugin = importlib.util.module_from_spec(plugin_spec)
plugin_spec.loader.exec_module(plugin)
plugin.register(PluginHost(str(BRAIN)))
(tool_name, tool_description, tool_handler), tool_options = PluginHost.registered[0]


def run_sync(coroutine):
    return asyncio.new_event_loop().run_until_complete(coroutine)


def ask(args, root=BRAIN):
    """Call the tool the way the hub would, for the brain at `root`."""
    return run_sync(tool_handler(args, PluginHost(str(root))))


def refused(args, root=BRAIN):
    return ask(args, root).startswith('ERROR')


check(
    'one tool, naota_memory, at level safe',
    tool_name == 'naota_memory' and tool_options.get('min_mode') == 'safe',
)
check('owner only: a customer-facing bot never sees it', 'naota_memory' in mcp_hub.OWNER_ONLY_TOOLS)
check(
    'description is plain and says the person has no other screen for this',
    'không có màn hình nào' in tool_description and has_no_dash(tool_description),
)
manifest = read(PLUGIN_DIR / 'plugin.yaml')
check(
    'manifest: bundled, on, lists the tool',
    'enabled: true' in manifest and '- naota_memory' in manifest,
)

# The brain's own memories.
memory_dir = main._brain_memory_dir(str(BRAIN))
facts = memory_dir / 'facts'
facts.mkdir(parents=True, exist_ok=True)
write(
    facts / 'kenh-ban.md',
    '---\ntype: business\nsource: chat 2026-10-03\n---\nBán nước mắm qua Zalo.\n',
)
write(memory_dir / 'MEMORY.md', '# Bộ nhớ\n- [Kênh bán](facts/kenh-ban.md) - Zalo\n')
listing = ask({'op': 'list'})
check(
    'list: each memory with slug, type, source, and the learning switch',
    'kenh-ban | business | chat 2026-10-03' in listing and 'Ghi nhớ mới: BẬT' in listing,
    listing,
)
reply = ask({'op': 'edit', 'slug': 'kenh-ban', 'text': 'Bán nước mắm qua Zalo và Facebook.'})
edited = read(facts / 'kenh-ban.md')
check(
    "edit rewrites it and marks it as the owner's",
    'Facebook' in edited and 'origin: owner-edited' in edited,
    reply,
)
check('edit of an unknown slug says so', refused({'op': 'edit', 'slug': 'khong-co', 'text': 'x'}))
reply = ask({'op': 'forget', 'slug': 'kenh-ban'})
tombstones = json.dumps(memory_control.forgotten(memory_dir), ensure_ascii=False)
check(
    'forget removes it, keeps only a fingerprint, says the chat stays',
    not (facts / 'kenh-ban.md').exists()
    and memory_control.is_forgotten(memory_dir, slug='kenh-ban')
    and 'nước mắm' not in tombstones
    and 'lịch sử chat' in reply,
    reply,
)
check('a path in the slug is refused', refused({'op': 'forget', 'slug': '../x'}))
reply = ask({'op': 'learning', 'enabled': False})
check(
    'learning off from chat',
    memory_control.learning_enabled(memory_dir) is False and 'TẮT' in reply,
)
check('learning: no value means show', 'TẮT' in ask({'op': 'learning'}))
ask({'op': 'learning', 'enabled': True})
check('learning back on', memory_control.learning_enabled(memory_dir) is True)
ask({'op': 'profile', 'text': 'Gọi tôi là anh. Trả lời ngắn.'})
check(
    "profile set from chat is in every brain's prompt",
    'Gọi tôi là anh' in main.build_system_prompt(str(BRAIN)),
)
check('profile: no text means show', 'Gọi tôi là anh' in ask({'op': 'profile'}))
ask({'op': 'profile', 'text': ''})
check('profile: empty text clears it', memory_control.read_profile() == '')
check('no brain: refuses instead of guessing', refused({'op': 'list'}, root=''))
check('unknown op lists the valid ones', 'lesson_revoke' in ask({'op': 'x'}))

# Lessons belonging to one assistant.
reply = ask({'op': 'lessons', 'agent': 'Viết bài'})
check(
    'an assistant with no lessons yet: says so (found by its name)',
    'Chưa có bài học' in reply,
    reply,
)
reply = ask({'op': 'lesson_add', 'agent': 'viet-bai', 'text': 'Luôn kèm giá trong bài.'})
check("lesson_add: the person's own lesson, used everywhere", 'dùng ở mọi nơi' in reply, reply)
agent_key = main._agent_jobs_key(main._brain_key(str(BRAIN)), 'viet-bai')
pulse = main._pulse_store()
active = agent_lessons.lessons(pulse, agent_key, status='active')
check(
    'it is stored as an owner lesson in scope *',
    active and active[0]['scope'] == '*' and active[0]['source'] == 'owner',
    active,
)
lesson_id = active[0]['id'] if active else 0
agent_memory = memory_dir / 'agents' / 'viet-bai'
agent_memory.mkdir(parents=True, exist_ok=True)
write(
    agent_memory / 'MEMORY.md',
    '# Viết bài\nPhần chủ viết.\n\n## Bài học (tự học)\n- Mở bài bằng câu hỏi\n- Dùng emoji\n',
)
reply = ask({'op': 'lessons', 'agent': 'viet-bai'})
check(
    'lessons lists stored ones (L) and old file ones (C)',
    f'L{lesson_id} | mọi nơi | owner' in reply
    and 'C1 | bài học cũ' in reply
    and 'C2 | bài học cũ (MEMORY.md) | Dùng emoji' in reply,
    reply,
)
revoke_stored = {'op': 'lesson_revoke', 'agent': 'viet-bai', 'id': f'L{lesson_id}'}
reply = ask(revoke_stored)
check(
    'revoke a stored lesson',
    'Đã thu hồi' in reply and agent_lessons.get(pulse, lesson_id)['status'] == 'revoked',
    reply,
)
check('revoking it again says there is none', refused(revoke_stored))
ask({'op': 'lesson_revoke', 'agent': 'viet-bai', 'id': 'C2'})
agent_file = read(agent_memory / 'MEMORY.md')
check(
    "remove one old file lesson, the owner's own part untouched",
    'Dùng emoji' not in agent_file
    and 'Mở bài bằng câu hỏi' in agent_file
    and 'Phần chủ viết.' in agent_file,
    agent_file,
)
check('an unknown assistant says so', refused({'op': 'lessons', 'agent': 'Không ai'}))

main_source = read(_paths.SERVER / 'main.py')

# The receipt shown under an answer, and no empty "đã quên" claims (memory_receipt).
write(facts / 'gio-mo-cua.md', '---\ntype: business\n---\nMở cửa 8h-21h.\n')
write(facts / 'xung-ho.md', '---\ntype: preference\n---\nGọi là anh.\n')
write(
    memory_dir / 'MEMORY.md',
    '# Bộ nhớ\n- [Giờ mở cửa](facts/gio-mo-cua.md)\n- [Xưng hô](facts/xung-ho.md)\n',
)
before_turn = memory_receipt.snapshot(memory_dir)
check(
    'nothing done in the turn: no receipt, and nothing changed',
    memory_receipt.facts_diff(before_turn, memory_dir) == []
    and not memory_receipt.changed(before_turn, memory_dir),
)
time.sleep(0.02)
write(facts / 'kenh-moi.md', '---\ntype: business\n---\nBán thêm qua TikTok.\n')
write(facts / 'xung-ho.md', '---\ntype: preference\n---\nGọi là anh Vương.\n')
ask({'op': 'forget', 'slug': 'gio-mo-cua'})
by_slug = {item['slug']: item for item in memory_receipt.facts_diff(before_turn, memory_dir)}
check(
    'the receipt knows what was saved, changed and forgotten in the turn, with titles',
    by_slug.get('kenh-moi', {}).get('act') == 'new'
    and by_slug['kenh-moi']['title'] == 'Bán thêm qua TikTok.'
    and by_slug.get('xung-ho', {}).get('act') == 'updated'
    and by_slug.get('gio-mo-cua', {}).get('act') == 'forgot'
    and by_slug['gio-mo-cua']['title'] == 'Giờ mở cửa',
    by_slug,
)
RECEIPT_OPEN = '<!-- NAOTA_NHO: '
receipt = memory_receipt.receipt_block(list(by_slug.values()), '/brain/x')
check(
    'hidden block the dashboard draws, with the brain for Undo',
    receipt.startswith(RECEIPT_OPEN)
    and json.loads(receipt[len(RECEIPT_OPEN) : -4])['brain'] == '/brain/x',
)
check(
    'plain fallback line',
    'Bán thêm qua TikTok.' in memory_receipt.receipt_text(list(by_slug.values())),
)
before_lesson = memory_receipt.snapshot(memory_dir)
check(
    'a lesson added through the tool counts as a change (no file moves)',
    ask({'op': 'lesson_add', 'agent': 'viet-bai', 'text': 'Ngắn gọn.'})
    and memory_receipt.changed(before_lesson, memory_dir),
)
before_failed_call = memory_receipt.snapshot(memory_dir)
ask({'op': 'forget', 'slug': 'khong-co'})
check(
    'a failed tool call is not a change',
    not memory_receipt.changed(before_failed_call, memory_dir),
)
CLAIMS = (
    'Dạ em đã ghi nhớ anh thích báo cáo buổi sáng.',
    'Em đã quên ghi nhớ về kênh bán rồi ạ.',
    'Mình đã nhớ rồi nhé!',
    'Em đã thu hồi bài học đó.',
    'I will remember that from now on.',
    'Saved to memory.',
)
NOT_CLAIMS = (
    'Em nhớ là anh nói bán qua Zalo.',
    'Doanh thu hôm nay 12 triệu.',
    'I remember you said Zalo.',
    'Anh muốn em ghi nhớ điều gì không?',
    '`em đã ghi nhớ` là câu mẫu trong code',
)
for sentence in CLAIMS:
    check(f'claim caught: {sentence}', memory_receipt.detect_claim(sentence) != '')
for sentence in NOT_CLAIMS:
    check(f'not a claim: {sentence}', memory_receipt.detect_claim(sentence) == '')
claim_note = memory_receipt.claim_note()
check(
    'the note is plain and says what to do',
    'không đổi gì' in claim_note and '\u2014' not in claim_note,
)

# push_to_chat: the receipt is stored with the line and also pushed live.
session_id = main.get_store().create_session(brain=main._brain_key(str(BRAIN)), channel='web')
published = []


async def capture_publish(event):
    published.append(event)


real_publish = main._CHAT_RUNTIME.publish
main._CHAT_RUNTIME.publish = capture_publish
try:
    run_sync(main.push_to_chat(session_id, 'Đã nhớ: x', nho=receipt))
    run_sync(main.push_to_chat(session_id, 'y', nho='<script>'))
finally:
    main._CHAT_RUNTIME.publish = real_publish
stored = [message['content'] for message in main.get_store().get_messages(session_id)]
check(
    'push_to_chat stores the receipt block with the line (F5 draws it again) and pushes it live',
    stored
    and stored[0].endswith(receipt)
    and published
    and published[0]['content'].endswith(receipt),
    stored,
)
check('push_to_chat takes only a real receipt block, nothing else', stored[-1] == 'y', stored)
TURN_WIRING = (
    't.mem_before = await asyncio.to_thread(memory_receipt.snapshot, _brain_memory_dir(t.brain))',
    'asyncio.to_thread(memory_receipt.facts_diff, t.mem_before, _brain_memory_dir(t.brain), t.sid)',
    'memory_receipt.detect_claim(t.answer)',
    'turn_started=(t.mem_before or {}).get("t0") or 0',
)
check(
    'the turn takes a snapshot first (in a thread), then pushes the receipt or the note after saving',
    all(snippet in main_source for snippet in TURN_WIRING),
)
check(
    'an agent lesson recorded in the turn counts as a change',
    'memory_control.note_change(_brain_memory_dir(brain))' in main_source,
)

# These lists are gone from the screens.
DASHBOARD = REPO / 'dashboard'
workspace_js = read(DASHBOARD / 'workspace.js')
index_html = read(DASHBOARD / 'index.html')
resonance_js = read(DASHBOARD / 'resonance-agent.js')
lessons_ui_js = read(DASHBOARD / 'agent-lessons-ui.js')
check(
    'the Naota Core card has no memory list',
    'NaotaCoreMemory' not in workspace_js
    and 'core-memory.js' not in index_html
    and not (DASHBOARD / 'core-memory.js').exists(),
)
check(
    'the Auto panel has no lessons list',
    '/resonance/lessons?' not in resonance_js and 'lessonsHtml' not in resonance_js,
)
check(
    'the pulse part keeps only the daily limit',
    all(gone not in lessons_ui_js for gone in ('/revoke', '/promote', 'legacy'))
    and 'lessons-budget-sel' in lessons_ui_js,
)

print()
if failures:
    print(f'FAIL - {len(failures)} check(s)')
    raise SystemExit(1)
print('OK - test_memory_chat: all pass')
