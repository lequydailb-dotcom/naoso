"""settings.json never loses the domain, sign-in or API keys because of a partial write.

    python tests/run.py settings_ghi_an_toan      (no network, temporary state folder)

Seen on a Docker VPS: after Caddy was rebuilt, HTTPS stopped working because `domain.custom` in
settings.json had gone empty. A code review found the cause: `write_settings()` REPLACED the whole
file with whatever it was given, and three callers handed it only a FRAGMENT:

  - GET /whatsapp/status (WhatsApp tab of the Admin Channels page) created a verify_token on first
    visit and wrote `{"whatsapp": {"verify_token": ...}}`, so merely OPENING the page wiped the config;
  - allowing a Zalo chat wrote `{"zalo_bot": {"chat_id": ...}}`;
  - allowing a Slack/WhatsApp/Discord/Lark user wrote `{"<channel>": {"allow": ...}}`.

The review also named three real risks: a corrupt file was read as defaults which the next write
then saved over it; writes were not atomic; read-modify-write had no lock.

Pinned here:
  1. Those three partial writes keep every other field (through the real endpoints).
  2. `update_settings` merges recursively and keeps sibling fields.
  3. Safety net: `write_settings` given a fragment (top-level keys missing) merges, never replaces.
  4. Writing a complete config can still clear things on purpose (not every write becomes a merge).
  5. Corrupt file: the bad copy is kept as `.bad-*`, the `.bak` is read, the next write keeps the domain.
  6. Atomic write: a failure halfway leaves the old file intact and no temp file behind.
  7. Concurrent updates from many threads: none is lost.
  8. A brief read failure (file locked) is not taken for a fresh install, and an empty config can
     never overwrite an installed machine (the Lark channel save bug).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import sys
import tempfile
import threading

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-settings-safe-')
import config as cfgmod  # noqa: E402

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

failed_names = []

DOMAIN = 'naota.example.com'
WORKSPACE = 'Cửa hàng A'
OPENROUTER_KEY = 'sk-or-test-1234'
TELEGRAM_CHAT = '111'


def check(name, passed, detail=''):
    print(('ok   ' if passed else 'FAIL ') + name + ('' if passed else f'  [{detail!r}]'))
    if not passed:
        failed_names.append(name)


def settings_files(pattern_suffix='*'):
    folder = cfgmod.SETTINGS_PATH.parent
    return list(folder.glob(cfgmod.SETTINGS_PATH.name + pattern_suffix))


def seed_live_machine():
    """Start from a machine in real use: domain, API key, Telegram and one Slack user set up."""
    for leftover in settings_files():
        leftover.unlink()
    config = cfgmod.read_settings()
    config['domain']['custom'] = DOMAIN
    config['workspace_name'] = WORKSPACE
    config.setdefault('model', {})['openrouter_api_key'] = OPENROUTER_KEY
    config['telegram']['chat_id'] = TELEGRAM_CHAT
    config['slack']['allow'] = 'U1'
    cfgmod.write_settings(config)


def lost_fields(config, skip=()):
    """Names of the seeded fields that no longer hold their seeded value."""
    expectations = [
        ('domain.custom', config['domain'].get('custom'), DOMAIN),
        ('workspace_name', config.get('workspace_name'), WORKSPACE),
        (
            'model.openrouter_api_key',
            (config.get('model') or {}).get('openrouter_api_key'),
            OPENROUTER_KEY,
        ),
    ]
    if 'telegram' not in skip:
        expectations.append(('telegram.chat_id', config['telegram'].get('chat_id'), TELEGRAM_CHAT))
    return [name for name, actual, wanted in expectations if actual != wanted]


def reseed_and_read(action):
    seed_live_machine()
    outcome = action()
    return outcome, cfgmod.read_settings()


# Part 1: the three partial writes, through the real endpoints.
import main  # noqa: E402
import owner_channels  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(main.app, base_url='http://localhost')

response, config = reseed_and_read(lambda: client.get('/whatsapp/status'))
check(
    'GET /whatsapp/status sinh verify_token mà giữ nguyên mọi trường khác',
    response.status_code == 200
    and not lost_fields(config)
    and bool(config['whatsapp'].get('verify_token')),
    lost_fields(config),
)

response, config = reseed_and_read(
    lambda: client.post('/zalo-bot/allow', data={'chat_id': 'zalo-99', 'on': '1'})
)
check(
    'cho phép chat Zalo giữ nguyên mọi trường khác',
    not lost_fields(config) and 'zalo-99' in str(config['zalo_bot'].get('chat_id')),
    (response.status_code, lost_fields(config)),
)

_, config = reseed_and_read(lambda: owner_channels.SLACK.allow('U2', True))
check(
    'cho phép người dùng Slack giữ nguyên mọi trường khác (cả danh sách cũ)',
    not lost_fields(config) and config['slack'].get('allow') == 'U1, U2',
    (lost_fields(config), config['slack'].get('allow')),
)

# Part 2: update_settings merges recursively.
_, config = reseed_and_read(lambda: cfgmod.update_settings({'domain': {'email': 'a@b.c'}}))
check(
    'update_settings giữ trường anh em',
    not lost_fields(config) and config['domain'].get('email') == 'a@b.c',
)

# Part 3: a fragment passed to write_settings by mistake is merged.
_, config = reseed_and_read(lambda: cfgmod.write_settings({'whatsapp': {'verify_token': 'x'}}))
check(
    'write_settings nhận một mảnh thì gộp, không xoá sạch file',
    not lost_fields(config) and config['whatsapp'].get('verify_token') == 'x',
    lost_fields(config),
)


# Part 4: clearing on purpose with a complete config still works.
def clear_domain_and_telegram():
    full = cfgmod.read_settings()
    full['domain']['custom'] = ''
    full['telegram']['chat_id'] = ''
    cfgmod.write_settings(full)


_, config = reseed_and_read(clear_domain_and_telegram)
check(
    'ghi cấu hình đầy đủ vẫn xoá được trường có chủ đích',
    config['domain'].get('custom') == '' and config['telegram'].get('chat_id') == '',
)


def drop_telegram_section():
    full = cfgmod.read_settings()
    full.pop('telegram')
    cfgmod.write_settings(full)


_, config = reseed_and_read(drop_telegram_section)
check(
    'bỏ hẳn một mục gốc có chủ đích (như đặt lại tài khoản) vẫn được',
    config['telegram'].get('chat_id') != TELEGRAM_CHAT
    and not lost_fields(config, skip=('telegram',)),
    config['telegram'].get('chat_id'),
)

# Part 5: a corrupt file must not fall back to defaults that then get saved.
seed_live_machine()
cfgmod.update_settings({'workspace_name': WORKSPACE})  # leaves a good .bak behind
good_text = cfgmod.SETTINGS_PATH.read_text(encoding='utf-8')
cfgmod.SETTINGS_PATH.write_text(good_text[: len(good_text) // 2], encoding='utf-8')  # cut JSON
config = cfgmod.read_settings()
check(
    'file hỏng: đọc bản dự phòng .bak, tên miền còn', not lost_fields(config), lost_fields(config)
)
check('file hỏng: giữ lại bản hỏng để cứu tay', len(settings_files('.bad-*')) == 1)
cfgmod.update_settings({'locale': {'ui_lang': 'vi'}})
config = cfgmod.read_settings()
check('file hỏng: lần ghi sau không làm mất tên miền', not lost_fields(config), lost_fields(config))

# Part 6: atomic write.
seed_live_machine()
bytes_before = cfgmod.SETTINGS_PATH.read_bytes()
real_replace = os.replace


def power_cut_replace(*args, **kwargs):
    raise OSError('giả lập mất điện giữa lúc thay file')


os.replace = power_cut_replace
try:
    try:
        cfgmod.update_settings({'domain': {'custom': 'khac.example.com'}})
    except OSError:
        pass
finally:
    os.replace = real_replace
check(
    'ghi lỗi giữa chừng: file cũ còn nguyên vẹn', cfgmod.SETTINGS_PATH.read_bytes() == bytes_before
)
check(
    'ghi lỗi giữa chừng: không sót file tạm',
    not list(cfgmod.SETTINGS_PATH.parent.glob('.settings.json.*.tmp')),
)

# Part 7: many threads updating at once.
seed_live_machine()
THREAD_COUNT = 16
writers = [
    threading.Thread(
        target=lambda index=index: cfgmod.update_settings({'dashboard': {f'k{index}': index}})
    )
    for index in range(THREAD_COUNT)
]
for writer in writers:
    writer.start()
for writer in writers:
    writer.join()
config = cfgmod.read_settings()
missing_keys = [i for i in range(THREAD_COUNT) if config['dashboard'].get(f'k{i}') != i]
check(
    'nhiều luồng cùng cập nhật: không thay đổi nào bị đè mất',
    not missing_keys and not lost_fields(config),
    missing_keys,
)


# Part 8: a BRIEF read failure must not look like a fresh install.
# Seen in the field: saving the Lark channel on the Admin Channels page wiped the account, the model
# and the admin channels, and the setup wizard came back. The path there: settings.json was locked
# for an instant (antivirus, os.replace on Windows) -> read failed -> the .bak failed too -> {} was
# returned, i.e. defaults, i.e. a fresh install; the cache kept that empty copy and the next save
# wrote it to disk.
from pathlib import Path  # noqa: E402


def is_installed(config):
    return (
        config.get('setup_done') is True
        and config['auth'].get('password_hash') == 'h'
        and not lost_fields(config)
    )


seed_live_machine()
config = cfgmod.read_settings()
config['setup_done'] = True
config['auth'] = {'username': 'admin', 'password_hash': 'h', 'salt': 's'}
cfgmod.write_settings(config)
cfgmod.write_settings(cfgmod.read_settings())  # now the .bak is a good copy too

real_read_text = Path.read_text
locked_reads_left = {'n': 0}


def read_text_while_locked(self, *args, **kwargs):
    if self.name.startswith(cfgmod.SETTINGS_PATH.name) and locked_reads_left['n'] > 0:
        locked_reads_left['n'] -= 1
        raise PermissionError(13, 'file đang bị khoá')
    return real_read_text(self, *args, **kwargs)


def read_fresh(lock_count):
    cfgmod._SETTINGS_CACHE['sig'] = None
    locked_reads_left['n'] = lock_count
    return cfgmod.read_settings()


Path.read_text = read_text_while_locked
try:
    config = read_fresh(3)  # locked for a few tens of milliseconds, then released
    check('khoá thoáng qua: đọc lại được bản thật, không ra máy mới', is_installed(config))

    try:
        read_fresh(10**6)  # locked for good, the .bak as well
        outcome = 'không ném'
    except cfgmod.SettingsUnreadable:
        outcome = 'ném'
    check(
        'khoá mãi cả file lẫn .bak: ném SettingsUnreadable, KHÔNG trả cấu hình mặc định',
        outcome == 'ném',
        outcome,
    )
    locked_reads_left['n'] = 0
    config = cfgmod.read_settings()
    check(
        'nhả khoá xong đọc lại bản thật (không giữ bản lỗi trong bộ nhớ đệm)',
        config.get('setup_done') is True and not lost_fields(config),
    )
finally:
    Path.read_text = real_read_text

# Last line of defence: wherever an empty config comes from, it may not overwrite an installed machine.
fresh_install_config = json.loads(json.dumps(cfgmod._DEFAULT))
fresh_install_config['lark'] = {
    'enabled': True,
    'app_id': 'cli_x',
    'app_secret': 's',
    'domain': 'lark',
    'allow': '',
}
try:
    cfgmod.write_settings(fresh_install_config)
    outcome = 'đã ghi'
except cfgmod.SettingsUnreadable:
    outcome = 'chặn'
config = cfgmod.read_settings()
check("CANARY: cấu hình 'máy mới cài' KHÔNG ghi đè được máy đã cài đặt", outcome == 'chặn', outcome)
check('chặn xong tài khoản, model, kênh vẫn nguyên', is_installed(config))

print()
if failed_names:
    print(f'ĐỎ {len(failed_names)} mục: ' + ', '.join(failed_names))
    sys.exit(1)
print('Tất cả xanh.')
