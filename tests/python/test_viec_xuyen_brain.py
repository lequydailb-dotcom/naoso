"""Recurring jobs that cross brains (spec).

    python tests/run.py viec_xuyen_brain

Five pieces are covered:
- Moving a loop between brains: success (file moves, runtime state follows), slug clash
  (refused, NOTHING overwritten), same brain on both sides (refused).
- Moving a reminder: the record lands in the right brain and keeps its id and chat_id; same
  brain refused.
- naota_schedule: the create confirmation NAMES THE BRAIN (piece 4, stops confusion at
  creation time).
- Telegram /brain is remembered: set it, "restart", read back the same brain; a deleted brain
  falls back to the default and its entry is cleaned (piece 5).
- GET /viec/all: every item carries the right brain_name/brain_path (piece 1, all brains in
  one list).

No network: everything calls plain functions or writes into temp folders.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import asyncio
import os
import shutil
import sys
import tempfile
from pathlib import Path

# main reads BRAINS_DIR and the state dir at import time, so both point at temp folders first.
STATE_DIR = tempfile.mkdtemp(prefix='naota-viec-state-')
BRAINS_ROOT = tempfile.mkdtemp(prefix='naota-viec-brains-')
os.environ['NAOTA_STATE_DIR'] = STATE_DIR
os.environ['BRAINS_DIR'] = BRAINS_ROOT
sys.path.insert(0, str(ROOT / 'system' / 'plugins' / 'naota-schedule'))

import main  # noqa: E402
import self_improve  # noqa: E402
import reminders as reminders_mod  # noqa: E402
import plugin as sched  # noqa: E402

failures = []


def check(label, passed):
    print(('ok  ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


def write_text(path, text):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


def temp_brain(tag):
    return tempfile.mkdtemp(prefix=f'naota-{tag}-')


def loop_md(brain, slug):
    return Path(brain) / 'Naota' / 'loops' / f'{slug}.md'


# ---------------- A. Moving a loop between brains ----------------
loops = self_improve.LoopFeature(
    self_improve.LoopDeps(
        build_system_prompt=lambda brain: 'SYS',
        brain_root=lambda brain: brain,  # the "brain" argument already is the vault path
        aux_model=lambda: None,
        atomic_write_text=write_text,
        project_root=Path('.'),
        state_dir=Path(STATE_DIR),
        safe_tools=[],
        readonly_tools=[],
    )
)

source_brain = temp_brain('brainA')
target_brain = temp_brain('brainB')
SLUG = 'quet-don'

sched._create_loop_file(
    source_brain, name='Quet don', prompt='Moi vong quet don moi.', schedule='120m'
)
check('A: loop tạo ở brain A đọc được', bool(loops.get_loop(source_brain, SLUG)))
loops._update_state(source_brain, SLUG, last_run=12345.0, runs_today=2)

moved = loops.move_loop(source_brain, target_brain, SLUG)
check('A: move_loop trả ok', moved.get('ok') is True)
check('A: loop BIẾN MẤT khỏi brain nguồn', loops.get_loop(source_brain, SLUG) is None)
check('A: loop XUẤT HIỆN ở brain đích', bool(loops.get_loop(target_brain, SLUG)))
check('A: file .md nguồn đã xoá', not loop_md(source_brain, SLUG).exists())
check('A: file .md đích tồn tại', loop_md(target_brain, SLUG).exists())
check(
    'A: state runtime (last_run) theo sang đích',
    loops.read_state(target_brain).get(SLUG, {}).get('last_run') == 12345.0,
)

# Clash: the target already holds this slug. Recreate it in A and move again: refused, and
# the copy in A survives.
sched._create_loop_file(source_brain, name='Quet don', prompt='ban sao.', schedule='120m')
clash = loops.move_loop(source_brain, target_brain, SLUG)
check('A: move vào brain đích đã có slug -> TỪ CHỐI (không ghi đè)', clash.get('ok') is False)
check("A: lỗi va chạm nói rõ 'đã có'", 'đã có' in (clash.get('error') or ''))
check('A: bản gốc ở A vẫn còn sau khi move bị từ chối', bool(loops.get_loop(source_brain, SLUG)))

check(
    'A: move nguồn==đích -> từ chối',
    loops.move_loop(source_brain, source_brain, SLUG).get('ok') is False,
)
check(
    'A: move loop không tồn tại -> lỗi',
    loops.move_loop(source_brain, target_brain, 'khong-ton-tai').get('ok') is False,
)


# ---------------- B. Moving a reminder between brains ----------------
async def pretend_telegram_send(chat_id, text):
    return True, ''


reminders = reminders_mod.RemindersFeature(
    reminders_mod.RemindersDeps(
        brain_root=lambda brain: brain,
        atomic_write_text=write_text,
        send_telegram=pretend_telegram_send,
        build_system_prompt=lambda brain: 'SYS',
        aux_model=lambda: None,
        safe_tools=[],
        readonly_tools=[],
        scheduler_brains=lambda: [],
    )
)


def reminders_with_id(brain, reminder_id):
    return [r for r in reminders._load(brain).get('reminders', []) if r['id'] == reminder_id]


reminder_source = temp_brain('remA')
reminder_target = temp_brain('remB')
created = reminders._create(
    reminder_source, 'goi khach X', delay_min=30, chat_id='777', label='Goi khach'
)
reminder_id = created['id']
check('B: nhắc tạo ở brain A đọc được', bool(reminders_with_id(reminder_source, reminder_id)))

check(
    'B: move nhắc trả ok',
    reminders.move(reminder_source, reminder_target, reminder_id).get('ok') is True,
)
check('B: nhắc BIẾN MẤT khỏi brain nguồn', not reminders_with_id(reminder_source, reminder_id))
landed = reminders_with_id(reminder_target, reminder_id)
check('B: nhắc XUẤT HIỆN ở brain đích, giữ id', len(landed) == 1)
check(
    'B: giữ nguyên chat_id (báo về đúng người)', bool(landed) and landed[0].get('chat_id') == '777'
)
check(
    'B: move nguồn==đích -> từ chối',
    reminders.move(reminder_target, reminder_target, reminder_id).get('ok') is False,
)
check(
    'B: move id không tồn tại -> lỗi',
    reminders.move(reminder_source, reminder_target, 'khong-co').get('ok') is False,
)


# ---------------- C. naota_schedule names the brain (piece 4) ----------------
named_vault = os.path.join(temp_brain('vault-kk'), 'KimKhiHaLoc')
os.makedirs(named_vault)
create_reply = asyncio.run(
    sched._do_create(
        named_vault, {'name': 'Quet don kho', 'prompt': 'quet don moi 2 tieng', 'schedule': '120m'}
    )
)
check('C: câu tạo LOOP nêu tên brain', 'KimKhiHaLoc' in create_reply)
direct_reply = sched._create_loop_file(
    temp_brain('vault-mb'),
    name='Viec X',
    prompt='lam gi do',
    schedule='120m',
    brain_name='MyBrain',
)
check(
    'C: _create_loop_file có brain_name -> chuỗi chứa brain', 'trong brain MyBrain' in direct_reply
)


# ---------------- D. Telegram /brain survives a restart (piece 5) ----------------
def simulate_restart():
    """Forget live sessions and reload the brain map from disk, like a fresh process."""
    main._TG_SESS.clear()
    main._TG_BRAIN_MAP.clear()
    main._TG_BRAIN_MAP.update(main._tg_load_brain_map())


picked_brain = Path(main.BRAINS_DIR) / 'TestBrainX'
picked_brain.mkdir(parents=True, exist_ok=True)
main._tg_set_brain('chat999', str(picked_brain))
check('D: set brain -> ghi map bền (tên brain)', main._TG_BRAIN_MAP.get('chat999') == 'TestBrainX')
check('D: map bền có ghi ra file', (Path(STATE_DIR) / 'tg_brain.json').exists())

simulate_restart()
check(
    'D: sau restart, /brain vẫn nhớ -> resolve đúng brain',
    Path(main._tg_brain('chat999')).name == 'TestBrainX',
)

# The remembered brain gets deleted: fall back to the default and drop the stale entry.
shutil.rmtree(picked_brain)
main._TG_SESS.clear()
check(
    'D: brain đã xoá -> KHÔNG kẹt vào brain không còn',
    Path(main._tg_brain('chat999')).name != 'TestBrainX',
)
check('D: entry brain đã xoá được dọn khỏi map', 'chat999' not in main._TG_BRAIN_MAP)


# ---------------- E. GET /viec/all tags every item with its brain (piece 1) ----------------
jobs_brain = Path(main.BRAINS_DIR) / 'ViecBrain'
write_text(
    jobs_brain / 'Naota' / 'loops' / 'test-loop.md',
    '---\ntype: loop\nname: Test Loop\nslug: test-loop\nenabled: false\n'
    'goal: custom\nmode: suggest\ninterval_min: 120\n---\n\nlam viec gi do moi vong\n',
)
overview = asyncio.run(main.viec_all())
group = next((b for b in overview.get('brains', []) if b.get('name') == 'ViecBrain'), None)
check('E: /viec/all trả nhóm brain ViecBrain', group is not None)
check('E: nhóm có loop vừa tạo', bool(group and group.get('loops')))
first_loop = group['loops'][0] if group and group.get('loops') else {}
check('E: item loop gắn brain_name đúng', first_loop.get('brain_name') == 'ViecBrain')
check('E: item loop gắn brain_path đúng', first_loop.get('brain_path') == group.get('path'))


print()
if failures:
    print(f'FAIL - {len(failures)} test hỏng: ' + '; '.join(failures))
    sys.exit(1)
print('OK - test_viec_xuyen_brain: tất cả pass')
