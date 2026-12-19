"""Files created from chat must be EXACT: written inside the brain folder, links that open when
clicked, and a lost session thread that gets re-seeded.

    python tests/run.py tao_file_tu_chat      (offline, no Claude sign-in needed)

Three problems that looked unrelated: asking "how many posts are unfinished" said 3 the first
time and 5 the next; the chat clearly said a file was written but the folder did not have it; a
file link in chat did nothing when clicked. All three had ONE cause:

  Claude Code was the ONLY one of the four chat engines still running with cwd = the PROJECT
  ROOT (`CLAUDE_CWD`, /app in Docker) instead of the brain folder; Codex, Antigravity, Grok and
  every workflow/loop/lint already used cwd=brain. A model writing "bai-viet/x.md" landed in
  /app (gone at the next container rebuild); chat links resolve against the brain, so they
  failed; and counting posts looked at /app one time and the brain the next, hence 3 then 5.

Moving the cwd has a cost, MEASURED on the `claude` 2.1.263 binary: transcripts live in
~/.claude/projects/<encoded cwd>/, so a session made in folder A and `--resume`d from B says
"No conversation found with session ID". Every older session misses its resume exactly once
after this change, and the previous code then SAVED that dead id and resumed it again next turn,
stalling the conversation for good. This file therefore guards all three layers: cwd, link
normalising, and recovery when the thread is lost.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path
import os
import re
import sys
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-taofile-')

import main  # noqa: E402
import claude_sdk_engine  # noqa: E402

failures = []


def check(label, passed, detail=''):
    note = f'  [{str(detail)[:200]}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failures.append(label)


SERVER_DIR = ROOT / 'server'
main_source = (SERVER_DIR / 'main.py').read_text(encoding='utf-8')


def in_main(*snippets):
    return all(snippet in main_source for snippet in snippets)


# ---- 1. both Claude Code chat paths run INSIDE the brain folder ----
# The Coding page runs its sessions in a REPO rather than the brain, so the four chat engines no
# longer take `_brain_root(brain)` directly but go through `_cwd_luot_chat(row, brain)`. The
# canary is not loosened for that: it still guards "the default is the brain, and never the
# project root", now on that helper itself, plus the fact that all four engines use it.
check(
    'dashboard: engine Claude dựng cwd qua _cwd_luot_chat',
    in_main(
        'claude_engine(system_prompt=SYSTEM_PROMPT, cwd=_cwd_luot_chat(t.row, t.brain), tag=t.tag)'
    ),
)
default_is_brain = re.search(
    r'def _cwd_luot_chat\(.*?\n    return _brain_root\(brain\)\n', main_source, re.S
)
check('CANARY: _cwd_luot_chat MẶC ĐỊNH vẫn trả gốc brain', default_is_brain is not None)
check(
    'CANARY: chỉ phiên của trang Coding mới đổi cwd (suy từ kho, không từ tên kênh)',
    in_main('coding_store.cwd_cua_phien(sid)'),
)
check(
    'CANARY: dashboard KHÔNG còn dựng engine chat với cwd=CLAUDE_CWD (gốc project)',
    not in_main('claude_engine(system_prompt=SYSTEM_PROMPT, cwd=CLAUDE_CWD, tag=turn_tag)'),
)
check(
    'telegram: engine Claude chạy trong brain, và dựng lại khi /brain đổi sang brain khác',
    in_main(
        'getattr(current_engine, "cwd", None) != root', 'cwd=root, tag=f"telegram:{turn.chat_id}"'
    ),
)
check(
    'telegram: file vừa ghi được thu theo thư mục brain, không theo gốc project',
    in_main(
        'cwd=root, exclude=turn.sess["sent"], vault_root=root)', 'return _brain_root(self.brain)'
    ),
)
# All four chat engines must share ONE cwd path. The first Coding page change only moved Claude
# and Codex and forgot Grok and Antigravity: the chip said "working in the repo" while the
# engine still sat in the brain, the very mismatch this canary exists to stop.
check(
    'bốn engine chat cùng tính cwd qua _cwd_luot_chat',
    all(
        f'{engine}(cwd=_cwd_luot_chat(t.row, t.brain)' in main_source
        for engine in ('CodexCLI', 'AntigravityCLI', 'GrokCLI')
    ),
)
# The hub (MCP, cron, reminders) belongs to the BRAIN, not to the open source tree: even with a
# repo cwd the three hub hooks still get the brain root.
check(
    'hub của ba engine CLI vẫn trỏ gốc brain kể cả khi cwd là repo',
    in_main(
        '_apply_codex_hub(codex, _brain_root(t.brain))',
        '_apply_grok_hub(grok, _brain_root(t.brain))',
        '_apply_antigravity_hub(agy, _brain_root(t.brain))',
    ),
)

# ---- 2. link normalising, checked against real files on disk ----
brain = Path(tempfile.mkdtemp(prefix='naota-brain-')).resolve()
posts_dir = brain / 'bai-viet'
posts_dir.mkdir()
(posts_dir / 'bai-1.txt').write_text('x', encoding='utf-8')
sources_dir = brain / '06 - Sources'
sources_dir.mkdir()
(sources_dir / 'ghi chu.md').write_text('y', encoding='utf-8')
outside = Path(tempfile.mkdtemp(prefix='naota-ngoai-')).resolve()
(outside / 'lac.md').write_text('z', encoding='utf-8')


def normalise(text, written=None):
    return main._chuan_hoa_link_file(str(brain), text, written)


def expect_normalised(label, text, expected, written=None):
    result = normalise(text, written)
    check(label, result == expected, result)


expect_normalised(
    'tuyệt đối TRONG brain → tương đối theo gốc brain',
    f'[bài 1]({brain}/bai-viet/bai-1.txt)',
    '[bài 1](bai-viet/bai-1.txt)',
)
expect_normalised(
    'tuyệt đối trong backtick → tương đối (khung chat mới biến thành link bấm được)',
    f'Đã lưu `{brain}/bai-viet/bai-1.txt`',
    'Đã lưu `bai-viet/bai-1.txt`',
)
expect_normalised(
    'tuyệt đối TRẦN trong brain → bọc backtick tương đối, giữ dấu câu',
    f'Đã lưu tại {brain}/bai-viet/bai-1.txt.',
    'Đã lưu tại `bai-viet/bai-1.txt`.',
)
# Windows drive paths. The bare-path pattern used to accept only `/...`, so on Windows "Đã lưu
# tại C:\...\bai-1.txt" never became a link, and `C:/...` was cut down to `/Users/...` and then
# resolved against the drive of the current folder.
expect_normalised(
    'CANARY: ổ đĩa không có thật không bị cắt đôi thành `C:` + link',
    'Xem Q:/khong/co/that.txt nhé',
    'Xem Q:/khong/co/that.txt nhé',
)
if os.name != 'nt':
    after_colon = f'tại:{brain}/bai-viet/bai-1.txt'
    check(
        'CANARY: `/...` đứng ngay sau `:` không bị cắt ra làm đường dẫn (trên Windows đó là `C:/...`)',
        normalise(after_colon) == after_colon,
    )
else:
    backslash = chr(92)
    windows_forms = (
        ('C:\\...', backslash.join([str(brain), 'bai-viet', 'bai-1.txt'])),
        ('C:/...', brain.as_posix() + '/bai-viet/bai-1.txt'),
    )
    for form, path in windows_forms:
        expect_normalised(
            f'Windows: đường dẫn trần {form} trong brain → bọc backtick tương đối, giữ dấu câu',
            f'Đã lưu tại {path}.',
            'Đã lưu tại `bai-viet/bai-1.txt`.',
        )
expect_normalised(
    '%20 trong link vault được gỡ (tên thật trên đĩa không có %20)',
    '[ghi chú](06%20-%20Sources/ghi%20chu.md)',
    '[ghi chú](06 - Sources/ghi chu.md)',
)
check(
    'tương đối đúng thì giữ nguyên',
    normalise('[bài 1](bai-viet/bai-1.txt)') == '[bài 1](bai-viet/bai-1.txt)',
)
not_files = '[a](https://x.vn/b.md) [b](#muc) [c](/files/raw?brain=x&path=y.md) [d](mailto:a@b.vn)'
expect_normalised('URL, anchor, /files/raw, mailto không bị đụng', not_files, not_files)
outside_link = f'[lạc]({outside}/lac.md)'
check(
    'CANARY: tuyệt đối NGOÀI brain giữ nguyên (không bịa một đường vào brain)',
    normalise(outside_link) == outside_link,
)
just_written = [str(posts_dir / 'bai-1.txt')]
expect_normalised(
    'sai thư mục nhưng đúng TÊN file vừa ghi trong lượt → trỏ sang file thật',
    '[bài](nhap/bai-1.txt)',
    '[bài](bai-viet/bai-1.txt)',
    just_written,
)
check(
    'sai thư mục mà KHÔNG có file nào trùng tên thì giữ nguyên (đừng đoán)',
    normalise('[bài](nhap/bai-9.txt)', just_written) == '[bài](nhap/bai-9.txt)',
)
check(
    'ảnh markdown cũng được chuẩn hoá',
    normalise(f'![sơ đồ]({brain}/bai-viet/bai-1.txt)') == '![sơ đồ](bai-viet/bai-1.txt)',
)
for label, text in (
    ('không có gì để đổi thì trả nguyên văn', 'chào anh, hôm nay 3/5 bài xong rồi'),
    ('backtick chứa lệnh/tên tool không bị đụng', 'gọi `naota_write_file` rồi `ls -la`'),
):
    check(label, normalise(text) == text)


# ---- 3. links into nothing are reported, not passed over ----
def missing(text):
    return main._missing_file_links(str(brain), text)


check(
    'link tới file không có trong brain → báo',
    missing('[x](bai-viet/khong-co.txt)') == ['bai-viet/khong-co.txt'],
)
check('link đúng → không báo', missing('[x](bai-viet/bai-1.txt)') == [])
real_outside = missing(f'[x]({outside}/lac.md)')
check(
    'a real file outside the brain is not reported missing (it exists, the engine did not make it up)',
    real_outside == [],
    real_outside,
)
check(
    'an absolute path outside the brain that does not exist is still reported',
    missing(f'[x]({outside}/khong-co.md)') == [f'{outside}/khong-co.md'],
)
check(
    'URL, anchor, link chữ (không phải đường dẫn file) không tính',
    missing('[x](https://a.vn/b.md) [y](#muc) [z](models)') == [],
)
many_links = ' '.join(f'[{index}](k/{index % 3}.md)' for index in range(12))
check('báo tối đa 5 và không lặp', len(missing(many_links)) == 3)
EM_DASH = '\u2014'
vietnamese_note = main._missing_file_links_note(['bai-viet/khong-co.txt'])
check(
    'câu báo kể tên file, chỉ chỗ tự kiểm, không dùng em dash',
    'bai-viet/khong-co.txt' in vietnamese_note
    and 'Tệp tin' in vietnamese_note
    and EM_DASH not in vietnamese_note,
)
language_token = main.localefmt.dat_ngon_ngu_yeu_cau('en')
try:
    english_note = main._missing_file_links_note(['bai-viet/khong-co.txt'])
finally:
    main.localefmt.bo_ngon_ngu_yeu_cau(language_token)
check(
    'an English page gets the note in English, with the file and the Files page',
    '`bai-viet/khong-co.txt`' in english_note
    and 'Files page' in english_note
    and 'Tệp tin' not in english_note
    and EM_DASH not in english_note,
    english_note,
)

# ---- 4. "written this turn" means: exists, inside the brain, freshly modified ----
turn_start = time.time() - 10
fresh_post = posts_dir / 'bai-2.txt'
fresh_post.write_text('m', encoding='utf-8')
old_post = posts_dir / 'bai-1.txt'
os.utime(old_post, (turn_start - 100, turn_start - 100))
candidates = ['bai-viet/bai-2.txt', str(old_post), str(outside / 'lac.md'), 'khong/co.txt']
written_now = main._files_vua_ghi(str(brain), candidates, turn_start)
check(
    'chỉ giữ file có thật + trong brain + vừa đổi; tương đối ghép theo gốc brain',
    written_now == [str(fresh_post)],
    written_now,
)

# ---- 5. a lost thread: the engine flags it and returns no dead id; main.py re-seeds ----
from claude_agent_sdk import ResultMessage  # noqa: E402


def result_message(subtype, is_error, turns, session_id, **extra):
    return ResultMessage(
        subtype=subtype,
        duration_ms=0,
        duration_api_ms=0,
        is_error=is_error,
        num_turns=turns,
        session_id=session_id,
        **extra,
    )


lost_events, lost_id = claude_sdk_engine.map_message(
    result_message(
        'error_during_execution',
        True,
        0,
        'id-chet',
        errors=['No conversation found with session ID: id-chet'],
    )
)
check(
    'CANARY: resume trượt → sự kiện error mang cờ resume_failed',
    any(event.get('resume_failed') for event in lost_events if event['type'] == 'error'),
    lost_events,
)
finals_without_id = all(
    event.get('session_id') is None for event in lost_events if event['type'] == 'final'
)
check(
    'CANARY: không trả session_id chết cho người gọi lưu lại (lưu là lượt sau kẹt tiếp)',
    lost_id is None and finals_without_id,
)
other_events, other_id = claude_sdk_engine.map_message(
    result_message('error_during_execution', True, 0, 's2', errors=['boom'])
)
check(
    'lỗi khác KHÔNG bị nhận nhầm là mất mạch',
    not any(event.get('resume_failed') for event in other_events) and other_id == 's2',
)
ok_events, ok_id = claude_sdk_engine.map_message(
    result_message('success', False, 1, 's3', result='ok')
)
check(
    'lượt thường giữ nguyên hợp đồng cũ',
    ok_id == 's3'
    and any(event['type'] == 'final' and event['content'] == 'ok' for event in ok_events),
)
engine_source = (SERVER_DIR / 'claude_sdk_engine.py').read_text(encoding='utf-8')
check(
    'engine: id chết bị bỏ ngay trong vòng đọc sự kiện',
    "elif event.get('resume_failed'):\n                        self.session_id = None"
    in engine_source,
)
check(
    'dashboard: mất mạch thì mồi lại từ kho phiên (cùng cách Codex)',
    in_main('lost = await _consume_claude(t, run, prompt', 'Naota đang khôi phục ngữ cảnh'),
)
check(
    'telegram: mất mạch thì mồi lại',
    in_main('thread_lost = await _run(prompt)', 'await _run(_engine_seed_prompt(turn, prompt))'),
)

# ---- 6. the prompt says: write files INSIDE the vault, link relatively, count with a tool ----
agentic_block = main.main_prompt_rendering.render_agentic_paths(
    str(brain), brain / 'agents', brain / 'workflows', brain / 'Naota/loops', brain / 'skills'
)
check(
    'production nối đúng renderer LỚP AGENTIC dùng chung',
    in_main('prompt += main_prompt_rendering.render_agentic_paths('),
)
check(
    'LỚP AGENTIC dặn ghi FILE THƯỜNG vào trong vault bằng đường dẫn tuyệt đối',
    'OTHER FILES (articles, reports, drafts, data): write them INSIDE the vault root'
    in agentic_block,
)
check(
    'LỚP AGENTIC dặn đếm/liệt kê file bằng tool ngay lúc đó (không nhớ lại lượt trước)',
    'list the folder again with a tool right then' in agentic_block,
)
# On purpose this rule is NOT in CLAUDE.md: that file is close to its 33,600 character ceiling
# (test_prompt_budget), while the agentic block reaches every engine every turn and carries the
# actual brain root path.
check(
    'luật ghi file mang ĐÚNG gốc brain đã render, không phải chữ chung chung',
    f'ABSOLUTE path `{brain}/<folder>/<file name>`' in agentic_block,
)
check(
    'dashboard: link trỏ vào hư không → đẩy một dòng riêng (cùng cách lời hứa suông)',
    in_main('await push_to_chat(t.sid, _missing_file_links_note(missing))'),
)
check(
    'telegram: nối dòng đó vào cuối tin',
    in_main(
        '_append_note(out, _missing_file_links_note(dangling))',
        'out["text"] = (out.get("text") or "") + "\\n\\n" + note',
    ),
)
# Every `response` frame of a chat engine passes through link normalising first.
normalising_sites = len(re.findall(r't\.answer = t\.link_files\(t\.answer', main_source))
check(
    'bốn engine CLI + engine API đều chuẩn hoá link trước khung response',
    normalising_sites >= 5,
    normalising_sites,
)

print('')
if failures:
    print(f'{len(failures)} test HỎNG: ' + ', '.join(failures))
    sys.exit(1)
print('Tất cả test tao_file_tu_chat đã qua.')
