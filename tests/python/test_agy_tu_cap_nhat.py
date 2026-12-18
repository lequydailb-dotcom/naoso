"""The Antigravity CLI (`agy`) must update itself, so that new models show up in Naota by themselves.

    python tests/run.py agy_tu_cap_nhat

Report: Gemini 4 Argon came out and Naota did not have it. The Antigravity model list comes
straight from `agy models`, so what was stuck was the binary itself: the Docker image installs
`agy` once into the data drive and never updates it, and a machine install only updates when
somebody does it by hand. Claude Code had the same illness and was cured in `claude_update`, with
one difference: this path also runs inside Docker, because `agy` lives in the home folder of the
user that runs Naota."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import subprocess
import sys
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-agy-upd-')

import agy_update as update_mod  # noqa: E402
import antigravity_cli  # noqa: E402
import claude_update  # noqa: E402
import deploy_info  # noqa: E402
import main  # noqa: E402

_failures = []


def record(label, passed, extra=''):
    print(
        ('ok   ' if passed else 'FAIL ')
        + label
        + (('  [' + str(extra) + ']') if extra and not passed else '')
    )
    if not passed:
        _failures.append(label)


class _RunResult:
    def __init__(self, rc, out):
        self.returncode, self.stdout, self.stderr = rc, out, ''


# Fakes `agy --version` and `agy update`: after an update, --version reports the new version.
def _fake_run(ban_truoc, ban_sau, rc_update=0, ra_update='✓ Updated'):
    state = {'da_update': False, 'lenh': []}

    def _chay(cmd, timeout):
        state['lenh'].append(cmd[1:])
        if cmd[1:] == ['update']:
            state['da_update'] = rc_update == 0
            return _RunResult(rc_update, ra_update)
        return _RunResult(0, f"{ban_sau if state['da_update'] else ban_truoc}\n")

    return _chay, state


_saved = (claude_update._chay, antigravity_cli.find_antigravity_cli, deploy_info.deploy_mode)
try:
    antigravity_cli.find_antigravity_cli = lambda: '/data/home/.local/bin/agy'
    # Case 1: a successful update reports the version change.

    claude_update._chay, _trace = _fake_run('1.3.5', '1.4.0')
    _result = update_mod.cap_nhat('tu_dong')
    record(
        'cập nhật thành công thì ok và báo phiên bản đổi',
        _result.get('ok')
        and _result.get('doi')
        and (_result['truoc'], _result['sau']) == ('1.3.5', '1.4.0'),
        _result,
    )
    record('gọi đúng lệnh `agy update`', ['update'] in _trace['lenh'], _trace['lenh'])
    record(
        'trạng thái được ghi để trang Models đọc', update_mod.doc_trang_thai().get('sau') == '1.4.0'
    )
    record('vừa thử xong thì chưa tới hạn chạy lại', not update_mod.den_han())
    record('qua 24 giờ thì tới hạn', update_mod.den_han(time.time() + update_mod.CHU_KY + 1))

    # Case 2: Docker still updates (unlike Claude Code), because agy lives in the folder of the user who runs Naota.
    deploy_info.deploy_mode = lambda: 'docker'
    claude_update._chay, _trace = _fake_run('1.3.5', '1.4.0')
    _result = update_mod.cap_nhat('tu_dong')
    record(
        'CANARY: bản Docker cũng chạy `agy update` (cài một lần trên ổ dữ liệu là kẹt mãi)',
        _result.get('ok') and ['update'] in _trace['lenh'],
        _result,
    )

    # Case 3: already on the latest version is ok but reports no change.
    claude_update._chay, _ = _fake_run(
        '1.3.5', '1.3.5', ra_update='✓ You are already on the latest version.'
    )
    _result = update_mod.cap_nhat()
    record(
        'đã mới nhất thì ok nhưng không báo đổi',
        _result.get('ok') and not _result.get('doi'),
        _result,
    )

    # Case 4: a failed update does not raise; it keeps the last line the CLI itself printed.
    claude_update._chay, _ = _fake_run(
        '1.3.5',
        '1.3.5',
        rc_update=1,
        ra_update='Checking...\npermission denied: /data/home/.local/bin/agy',
    )
    _result = update_mod.cap_nhat()
    record(
        'hỏng thì ok=False kèm dòng lỗi cuối của CLI',
        not _result.get('ok') and 'permission denied' in (_result.get('error') or ''),
        _result,
    )

    # Case 5: no agy installed is reported in words and nothing is run.
    antigravity_cli.find_antigravity_cli = lambda: None
    _result = update_mod.cap_nhat()
    record(
        'máy chưa cài agy thì báo bằng lời, không chạy gì',
        not _result.get('ok') and _result.get('error'),
        _result,
    )

    antigravity_cli.find_antigravity_cli = lambda: '/data/home/.local/bin/agy'
    # Case 6: a changed version drops the remembered model list, so new models show at once instead of
    # after the 10 minute cache.
    claude_update._chay, _ = _fake_run('1.3.5', '1.4.0')
    main._PROV_MODELS_CACHE['antigravity-cli'] = {
        'ids': ['gemini-3.8-flash-high'],
        'ts': time.time(),
    }
    asyncio.run(main._cap_nhat_agy('tu_dong'))
    record(
        'lên bản mới thì xoá cache danh sách model của Antigravity',
        'antigravity-cli' not in main._PROV_MODELS_CACHE,
        main._PROV_MODELS_CACHE.get('antigravity-cli'),
    )
    claude_update._chay, _ = _fake_run('1.4.0', '1.4.0')
    main._PROV_MODELS_CACHE['antigravity-cli'] = {'ids': ['x'], 'ts': time.time()}
    asyncio.run(main._cap_nhat_agy('tu_dong'))
    record('không đổi bản thì giữ cache', 'antigravity-cli' in main._PROV_MODELS_CACHE)

    # Case 7: it can be switched off, and a loop is started at boot.
    os.environ['NAOTA_AGY_AUTO_UPDATE'] = '0'
    record('NAOTA_AGY_AUTO_UPDATE=0 thì tắt', not update_mod.bat())
    os.environ.pop('NAOTA_AGY_AUTO_UPDATE', None)
    record('mặc định bật', update_mod.bat())
    main_src = (SERVER / 'main.py').read_text(encoding='utf-8')
    record(
        'server có vòng tự cập nhật agy lúc khởi động, không chặn Docker',
        'async def _tu_cap_nhat_agy' in main_src
        and 'docker'
        not in main_src[
            main_src.index('async def _tu_cap_nhat_agy') : main_src.index(
                'async def _tu_cap_nhat_agy'
            )
            + 900
        ],
    )
    record(
        'trang Models đọc được lần cập nhật gần nhất',
        'cap_nhat=agy_update.doc_trang_thai()' in main_src,
    )
finally:
    claude_update._chay, antigravity_cli.find_antigravity_cli, deploy_info.deploy_mode = _saved

print()
if _failures:
    print(f'FAIL {len(_failures)} mục: ' + ', '.join(_failures))
    sys.exit(1)
print('OK - test_agy_tu_cap_nhat: tất cả pass')
