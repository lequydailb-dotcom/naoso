"""Schedules on the Recurring page must be readable and editable.

Run with `python tests/run.py lich_ro_rang` (offline).

Four bugs met in the same spot:
1. A job card showed only "cron 0 7 * * *". Most owners cannot read cron, and even those who
   can were not told when the NEXT run would be.
2. A cron reminder could not be edited or deleted once made. Cancel (kept in history) and
   Move brain were the only actions, so changing the time meant deleting and starting over.
3. Cron jobs were too easy to make. Naota would set up "report on Telegram every morning"
   with Telegram not connected; the job ran on time and its result went nowhere, unseen.
4. The "self improvement loop" came back after every delete and on every fresh install.
"""

import json
import re
import tempfile
from pathlib import Path

from _paths import ROOT, SERVER  # noqa: E402,F401  (puts server/ on sys.path)

import cron_util  # noqa: E402
import reminders  # noqa: E402
import self_improve  # noqa: E402

# Reminders are listed and edited on the Tasks page; the old Scheduled page in console.js is gone.
TASKS = (ROOT / 'dashboard' / 'tasks.js').read_text(encoding='utf-8')
PLUGIN = (ROOT / 'system' / 'plugins' / 'naota-schedule' / 'plugin.py').read_text(encoding='utf-8')
# Dashboard wording lives in the i18n dictionaries; the Vietnamese one must at least parse.
VI = json.loads((ROOT / 'dashboard' / 'i18n' / 'vi.json').read_text(encoding='utf-8'))

failed_names = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failed_names.append(name)


def write_file(path, text):
    """Stand-in for the app's atomic write: make the folder, write UTF-8 with LF endings."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8', newline='\n')


def new_reminders(notify_ready=None):
    """A RemindersFeature on a fresh temp brain, with no network and no engine."""
    brain_dir = Path(tempfile.mkdtemp(prefix='naota-lich-brain-'))

    async def send_nowhere(chat_id, text):
        return True, ''

    feature = reminders.RemindersFeature(
        reminders.RemindersDeps(
            brain_root=lambda name: str(brain_dir),
            atomic_write_text=write_file,
            send_telegram=send_nowhere,
            build_system_prompt=lambda name: '',
            aux_model=lambda: None,
            safe_tools=[],
            readonly_tools=[],
            scheduler_brains=lambda: [],
            notify_ready=notify_ready,
        )
    )
    return feature, str(brain_dir)


def new_loops():
    """A LoopFeature over a temp state dir and brain; also returns where its config lives."""
    state_dir = Path(tempfile.mkdtemp(prefix='naota-lich-state-'))
    brain_dir = Path(tempfile.mkdtemp(prefix='naota-lich-loopbrain-'))
    feature = self_improve.LoopFeature(
        self_improve.LoopDeps(
            build_system_prompt=lambda name: '',
            brain_root=lambda name: str(brain_dir),
            aux_model=lambda: None,
            atomic_write_text=write_file,
            project_root=Path('.'),
            state_dir=state_dir,
            safe_tools=[],
            readonly_tools=[],
        )
    )
    return feature, str(brain_dir), state_dir / 'loop_config.json'


def reminder_of(result):
    return result.get('reminder') or {}


def legacy_loops(feature, brain):
    return [loop for loop in feature.list_loops(brain) if loop['slug'] == self_improve.LEGACY_SLUG]


def migrated_mark(config_path):
    return json.loads(config_path.read_text(encoding='utf-8')).get(self_improve.MIGRATED_KEY)


def creates_ok(feature, brain, **kw):
    """True when the reminder got made. Only the missing-channel refusal counts as False;
    any other error is left to surface."""
    try:
        return bool(feature._create(brain, kw.pop('text', 'Việc test'), **kw).get('id'))
    except reminders.NotifyNotReady:
        return False


def cron_reads_as_words():
    describe = cron_util.describe_cron
    check('cron mỗi ngày đọc ra giờ cụ thể', describe('0 7 * * *') == '7:00 mỗi ngày')
    check('cron bước phút đọc ra chu kỳ', describe('*/30 * * * *') == 'mỗi 30 phút')
    # Weekday names come from the language registry and are capitalised ("Thứ Hai") like the
    # clock line. This only cares that the day is named, so compare in lower case.
    check('cron theo thứ nói rõ thứ', 'thứ hai' in describe('0 9 * * 1').lower())
    check('và cron đọc được sang tiếng Anh', 'monday' in describe('0 9 * * 1', 'en').lower())
    check('cron theo ngày trong tháng nói rõ ngày', 'ngày 1' in describe('0 0 1 * *'))
    check('macro @daily cũng đọc được', describe('@daily') == '0:00 mỗi ngày')
    check(
        'nhiều mốc giờ trong ngày liệt kê đủ',
        describe('30 8,17 * * *').startswith('8:30, 17:30'),
    )
    # Anything unusual comes back raw: an ugly expression beats a wrong time in plain words.
    check(
        'cron vừa giới hạn thứ vừa giới hạn ngày thì trả nguyên văn',
        describe('0 7 1 * 1') == '0 7 1 * 1',
    )
    check('cron rác không làm vỡ chỗ hiển thị', describe('khong phai cron') == 'khong phai cron')


def views_edit_and_delete():
    feature, brain = new_reminders()
    made = feature._create(
        brain, 'Báo doanh thu', cron='0 7 * * *', label='Bản tin sáng', mode='task'
    )
    view = feature.pending_views(brain)[0]
    check(
        'view có cron_human để thẻ việc nói được lịch bằng lời',
        view.get('cron_human') == '7:00 mỗi ngày',
    )
    check(
        'view có due_at + due_human cho lần chạy kế tiếp',
        view.get('due_at', 0) > 0
        and re.match(r'\d{2}:\d{2} \d{2}/\d{2}/\d{4}', view.get('due_human', '')),
    )

    first_due = view['due_at']
    edited = feature.update(brain, made['id'], cron='0 20 * * *', label='Bản tin tối')
    check('sửa cron trả về ok', edited.get('ok') is True)
    check(
        'sửa cron cập nhật luôn lời đọc', reminder_of(edited).get('cron_human') == '20:00 mỗi ngày'
    )
    check('sửa cron tính lại lần chạy kế tiếp', reminder_of(edited).get('due_at') != first_due)
    check('sửa được cả tên', reminder_of(edited).get('label') == 'Bản tin tối')
    one_off = feature.update(brain, made['id'], at='9h30')
    check(
        'đổi lịch lặp sang hẹn một lần thì bỏ cron',
        one_off.get('ok') is True and reminder_of(one_off).get('cron') == '',
    )
    check(
        'sửa cron sai cú pháp báo lỗi rõ, không ghi bừa',
        feature.update(brain, made['id'], cron='99 * * * *').get('ok') is False,
    )
    check(
        'sửa id không tồn tại báo lỗi',
        feature.update(brain, 'r_khong_co', label='x').get('ok') is False,
    )
    check(
        'xoá hẳn thì mất khỏi kho',
        feature.delete(brain, made['id']) is True and not feature.pending_views(brain),
    )
    check(
        'xoá lần hai trả False (không giả vờ thành công)',
        feature.delete(brain, made['id']) is False,
    )

    # Cancel is not delete: the record stays so the history can still be looked up.
    other, other_brain = new_reminders()
    pill = other._create(other_brain, 'Uống thuốc', delay_min=30)
    other.cancel(other_brain, pill['id'])
    stored = other._load(other_brain).get('reminders', [])
    check(
        'huỷ chỉ đổi trạng thái, bản ghi vẫn còn trong kho',
        any(item.get('id') == pill['id'] for item in stored),
    )
    check(
        'mục đã huỷ thì không sửa được nữa (tạo mới thay vì hồi sinh)',
        other.update(other_brain, pill['id'], label='x').get('ok') is False,
    )


def no_silent_jobs_without_a_channel():
    feature, brain = new_reminders(notify_ready=lambda: (False, 'bot Telegram chưa bật'))
    refused = False
    reason = ''
    try:
        feature._create(brain, 'Bản tin sáng', cron='0 7 * * *', mode='task')
    except reminders.NotifyNotReady as error:
        refused = True
        reason = str(error)
    check('chưa đấu Telegram thì chặn tạo job báo kết quả', refused)
    check('lời chặn nói rõ THIẾU GÌ', refused and 'bot Telegram chưa bật' in reason)
    check('lời chặn chỉ luôn chỗ sửa', refused and 'Kênh' in reason)
    check(
        'nhắc thường cũng bị chặn (nhắc mà không ai nhận thì vô nghĩa)',
        not creates_ok(feature, brain, delay_min=10, mode='notify'),
    )
    check(
        'user đồng ý thì tạo tiếp được bằng allow_no_channel',
        creates_ok(feature, brain, cron='0 7 * * *', mode='task', allow_no_channel=True),
    )

    # Script jobs are monitors and reminders.py keeps quiet when their stdout is empty, so a
    # missing channel is no reason to refuse them; refusing would break a feature that works.
    scripts_dir = Path(brain) / 'Naota' / 'scripts'
    scripts_dir.mkdir(parents=True, exist_ok=True)
    (scripts_dir / 'ping.py').write_text("print('[SILENT]')\n", encoding='utf-8')
    check(
        'job script KHÔNG bị chặn (giám sát im lặng là bình thường)',
        creates_ok(feature, brain, text='', mode='script', script='ping.py', delay_min=5),
    )

    # Editing a script job may rename or reschedule it but must not switch its kind: that
    # would lose the script file name and leave a pointless plain reminder.
    script_job = feature._create(
        brain, '', mode='script', script='ping.py', delay_min=5, label='Ping máy'
    )
    edited = feature.update(
        brain, script_job['id'], mode='notify', label='Ping máy chủ', cron='*/10 * * * *'
    )
    check(
        'sửa job script giữ nguyên kiểu script',
        edited.get('ok') is True and reminder_of(edited).get('mode') == 'script',
    )
    check(
        'sửa job script vẫn đổi được tên và lịch',
        reminder_of(edited).get('label') == 'Ping máy chủ'
        and reminder_of(edited).get('cron') == '*/10 * * * *',
    )
    check(
        'dashboard khoá nút Kiểu khi sửa job script',
        "script: raw.mode === 'script'" in TASKS
        and re.search(r"me \|\| file\.script\s*\? ''\s*:", TASKS) is not None
        and re.search(
            r'const fields = file\.script\s*\? \{ id: file\.edit, brain: b, text: textValue \}\s*:',
            TASKS,
        )
        is not None,
    )

    connected, connected_brain = new_reminders(notify_ready=lambda: (True, ''))
    created = connected._create(connected_brain, 'Bản tin sáng', cron='0 7 * * *', mode='task')
    check('đã đấu Telegram thì tạo bình thường', created.get('cron') == '0 7 * * *')
    check(
        'thiếu dep kiểm tra thì không dựng rào (test/embed tối giản)',
        new_reminders()[0].notify_status()[0] is True,
    )


def legacy_loop_stays_gone():
    # Fresh install: register_brain() writes loop_config.json only to remember the brains.
    fresh, fresh_brain, fresh_cfg = new_loops()
    write_file(
        fresh_cfg, json.dumps({'brain': 'brain', 'brains': [fresh_brain]}, ensure_ascii=False)
    )
    fresh.ensure_migrated()
    check(
        'config rỗng thì KHÔNG dựng loop legacy (bản cài mới phải sạch)',
        not fresh.list_loops(fresh_brain),
    )
    check(
        'đã soát một lần thì đóng dấu lại, khỏi soát lại mỗi lần khởi động',
        migrated_mark(fresh_cfg) is True,
    )

    # A real old install with a custom_goal is migrated once, and once deleted it stays deleted.
    upgraded, upgraded_brain, upgraded_cfg = new_loops()
    old_config = {
        'brain': 'brain',
        'mode': 'auto',
        'interval_min': 30,
        'custom_goal': 'Đọc Hermes rồi cải tiến 1 thứ',
    }
    write_file(upgraded_cfg, json.dumps(old_config, ensure_ascii=False))
    upgraded.ensure_migrated()
    moved = legacy_loops(upgraded, upgraded_brain)
    check(
        'bản cũ có nội dung thật thì vẫn migrate (không mất việc của người dùng)', len(moved) == 1
    )
    check(
        'migrate giữ nguyên nội dung vào thân file',
        moved and 'Hermes' in (moved[0].get('body') or ''),
    )
    upgraded.delete_loop(upgraded_brain, self_improve.LEGACY_SLUG)
    upgraded._migrated = False  # as if the server had just restarted
    upgraded.ensure_migrated()
    check(
        'xoá rồi khởi động lại thì loop legacy KHÔNG mọc lại',
        not legacy_loops(upgraded, upgraded_brain),
    )
    upgraded.write_config({'brain': 'brain', 'enabled': False, 'custom_goal': ''})
    check(
        'lệnh ghi config legacy rỗng cũng không dựng lại loop đã xoá',
        not legacy_loops(upgraded, upgraded_brain),
    )

    # The config names a vault this machine no longer has. brain_root() then falls back to
    # the default brain and the old loop would land in an unrelated brain; that is exactly how
    # a stray self improvement loop showed up in a customer's Brain Default.
    orphan, orphan_brain, orphan_cfg = new_loops()
    gone_vault = {'brain': r'D:\Vault Da Bi Xoa', 'enabled': True, 'custom_goal': 'việc cũ'}
    write_file(orphan_cfg, json.dumps(gone_vault, ensure_ascii=False))
    orphan.ensure_migrated()
    check(
        'vault cũ không còn thì KHÔNG dồn loop cũ sang brain khác',
        not legacy_loops(orphan, orphan_brain),
    )
    check('trường hợp đó cũng đóng dấu để khỏi soát lại mãi', migrated_mark(orphan_cfg) is True)


def dashboard_and_tool_wiring():
    # The reminder card has its own next-run key apart from the loop card: a loop prints
    # "next ~<time>" because its cycle is approximate, a reminder prints an exact time with no
    # tilde. Sharing one key would put a false "~" on reminders.
    check(
        'thẻ nhắc hẹn hiện lần chạy kế tiếp bằng ngày giờ cụ thể',
        "phrase('nv.rep.next', { t: entry.next ? whenLabel(entry.next) : '-' })" in TASKS
        and re.search(
            r'function whenLabel\(sec\) \{\s*const dayVal = new Date\(sec \* 1000\);\s*return `\$\{dayTitle\(isoDate\(dayVal\)\)\}',
            TASKS,
        )
        is not None,
    )
    check('thẻ nhắc hẹn hiện cron bằng lời', 'if (rec.cron_human) return rec.cron_human;' in TASKS)
    check(
        'nhắc hẹn có Sửa và Xoá',
        "['edit', 'pencil', 'nv.a.edit']" in TASKS and "'/reminders/delete'" in TASKS,
    )
    check('form sửa được nhắc hẹn qua /reminders/update', "'/reminders/update'" in TASKS)
    check(
        'thiếu kênh báo thì hỏi lại chứ không im lặng',
        'rec.can_force' in TASKS and "phrase('nv.f.force')" in TASKS,
    )
    check(
        'trang Nhiệm vụ cảnh báo khi chưa có kênh báo',
        'bad = nt.ok === false' in TASKS and "phrase('nv.nochan.go')" in TASKS,
    )
    check(
        'tool naota_schedule có op=update để sửa lịch bằng chat',
        '"update"' in PLUGIN and '_do_update' in PLUGIN,
    )
    check(
        'tool KHÔNG tự vượt rào thiếu kênh',
        'KHÔNG tự quyết hộ' in PLUGIN and 'allow_no_channel' in PLUGIN,
    )


cron_reads_as_words()
views_edit_and_delete()
no_silent_jobs_without_a_channel()
legacy_loop_stays_gone()
dashboard_and_tool_wiring()

if failed_names:
    raise SystemExit(f'\nFAIL - test_lich_ro_rang: {len(failed_names)} lỗi: {failed_names}')
print('\nOK - test_lich_ro_rang: tất cả pass')
