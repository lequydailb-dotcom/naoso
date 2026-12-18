"""A LONG chat in Vietnamese through the Antigravity CLI must not blow up with "Argument list too long".

    python tests/run.py agy_prompt_dai      (no network, agy need not be installed)

The bug: a 33-message Vietnamese conversation made Naota return two red bubbles

    OSError: [Errno 7] Argument list too long: '/opt/naota/agy'

and then "(no content returned)". Short chats were fine, so it looked random.

Two bugs stacked, and the first one explains why only Vietnamese was hit:

1. `_chon_duong` measured the prompt with `len()`, the number of Unicode CHARACTERS, while the Linux
   kernel applies MAX_ARG_STRLEN (131,072) to the BYTES of the UTF-8 string. Vietnamese costs about
   1.3 bytes per character, so a 120,000-character prompt is ~156,000 bytes: over the real limit
   while the measure still said "fits in argv". The same length in English is 120,000 bytes and
   passes, which is exactly why the failure looked random.

2. There was no safety net. E2BIG raised in `Popen` was wrapped into an `OSError: ...` string and
   shown to the user as-is: a sentence they cannot act on, and the whole turn lost, although Naota
   already had two routes without a limit (stdin, context file) right there."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import errno
import json
import os
import stat
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-agydai-'))

import antigravity_cli as agy_mod  # noqa: E402

_failures = []


def record(label, passed, extra=''):
    print(
        ('ok   ' if passed else 'FAIL ')
        + label
        + (('  [' + str(extra) + ']') if extra and not passed else '')
    )
    if not passed:
        _failures.append(label)


def chay(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


# Part 1: measure length in the unit the operating system counts (bytes), not characters.
_VI_SENT = 'Đọc và trích xuất bài viết từ URL này giúp mình nhé. '
_EN_SENT = 'Please read and extract the article from this URL for me. '

record('tiếng Anh: byte == ký tự (ASCII)', agy_mod._do_dai_argv(_EN_SENT) == len(_EN_SENT))
record(
    f'tiếng Việt: byte > ký tự ({agy_mod._do_dai_argv(_VI_SENT)} > {len(_VI_SENT)})',
    agy_mod._do_dai_argv(_VI_SENT) > len(_VI_SENT),
)


# This number is what made the bug: measured with len(), 120k Vietnamese characters "fit" under the
# 120k cap. The chosen size is 100,700 CHARACTERS (under the cap by len()) but about 131,000 BYTES
# (over the real cap), exactly the gap a Vietnamese conversation falls into.
_vi_blob = _VI_SENT * 1900
record(
    f'CANARY: khối tiếng Việt {len(_vi_blob):,} ký tự (LỌT trần nếu đếm ký tự) '
    f'= {agy_mod._do_dai_argv(_vi_blob):,} byte (VƯỢT trần {agy_mod._tran_argv():,})',
    len(_vi_blob) < agy_mod._tran_argv() < agy_mod._do_dai_argv(_vi_blob),
)


# Part 2: _chon_duong. A long Vietnamese prompt must leave the argv route.
_HELP_TEXT = (
    'Usage: agy [OPTIONS]\n  -p, --print <PROMPT>\n  --model <M>\n'
    '  --output-format <F>\n  --conversation <ID>\n'
)


def _fake_agy(dong_ra, ma=0):
    fake_dir = Path(tempfile.mkdtemp(prefix='naota-fakeagy-dai-'))
    agy_path = fake_dir / 'agy'
    agy_path.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "a = sys.argv[1:]\n"
        f"if '--help' in a:\n    sys.stdout.write({_HELP_TEXT!r}); sys.exit(0)\n"
        "try:\n    _sd = sys.stdin.read()\nexcept Exception:\n    _sd = ''\n"
        f"open({str(fake_dir / 'argv.txt')!r}, 'w').write('\\x00'.join(a))\n"
        f"open({str(fake_dir / 'stdin.txt')!r}, 'w').write(_sd or '')\n"
        f"for l in {json.dumps(dong_ra)}:\n    print(l, flush=True)\n"
        f"sys.exit({ma})\n",
        encoding='utf-8',
    )
    agy_path.chmod(agy_path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return str(agy_path), fake_dir


_LINES = [
    json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'Xong rồi nhé.'}})
]

_agy_cli, _work = _fake_agy(_LINES)
_real_find = agy_mod.find_antigravity_cli
agy_mod.find_antigravity_cli = lambda: _agy_cli
agy_mod._HELP_CACHE.update(path=_agy_cli, text=_HELP_TEXT, ts=float('inf'))

# Measuring stdin costs a real model call, so the answer is pre-seeded and the test does not run the
# measurement.
agy_mod._ghi_nho_duong(
    {
        'chu_ky': agy_mod._chu_ky_cli(_agy_cli),
        'duong': 'stdin:trong',
        'vi_sao': 'test',
        'ts': __import__('time').time(),
    }
)

try:
    cli_long = agy_mod.AntigravityCLI(cwd=str(_work), tag='test')
    record(
        'prompt NGẮN vẫn đi argv (đường trung thực nhất, không đổi hành vi cũ)',
        cli_long._chon_duong('chào em') == 'argv',
    )
    _long_route = cli_long._chon_duong(_vi_blob)
    record(
        f'prompt DÀI tiếng Việt KHÔNG đi argv nữa (chọn: {_long_route})',
        _long_route != 'argv',
        _long_route,
    )
    record(
        'và đường thay thế là stdin hoặc file (hai đường không có trần)',
        _long_route.startswith('stdin') or _long_route == 'file',
        _long_route,
    )

    # The threshold has to sit in the right place: the same number of ASCII characters still fits argv.
    # That proves the measurement follows real bytes and was not simply tightened until the test passed.
    _en_blob = 'x' * len(_vi_blob)
    record(
        f'cùng {len(_en_blob):,} ký tự nhưng ASCII thì vẫn vừa argv (không siết bừa)',
        cli_long._chon_duong(_en_blob) == 'argv',
    )
finally:
    agy_mod.find_antigravity_cli = _real_find


# Part 3, safety net: if E2BIG still happens, switch route instead of showing the raw error. The
# measurement above can still miss in real life, because ARG_MAX is one cap shared by argv AND the
# environment, so a machine with a big environment fails even when the prompt fits MAX_ARG_STRLEN.
# The first attempt (prompt in argv) raises E2BIG like the Linux kernel; later attempts run for real.
_agy_cli_b, _work_b = _fake_agy(_LINES)
_real_popen = agy_mod.subprocess.Popen
_attempts = {'n': 0}


def _popen_e2big(args, **kw):
    _attempts['n'] += 1
    if _attempts['n'] == 1:
        raise OSError(errno.E2BIG, 'Argument list too long', args[0])
    return _real_popen(args, **kw)


try:
    agy_mod.find_antigravity_cli = lambda: _agy_cli_b
    agy_mod._HELP_CACHE.update(path=_agy_cli_b, text=_HELP_TEXT, ts=float('inf'))
    agy_mod._ghi_nho_duong(
        {
            'chu_ky': agy_mod._chu_ky_cli(_agy_cli_b),
            'duong': 'stdin:trong',
            'vi_sao': 'test',
            'ts': __import__('time').time(),
        }
    )
    agy_mod.subprocess.Popen = _popen_e2big

    g2 = agy_mod.AntigravityCLI(cwd=str(_work_b), tag='test')

    async def _thu():
        ra = []
        async for ev in g2.query('chào em'):
            ra.append(ev)
        return ra

    evs = chay(_thu())
    errors = [evt for evt in evs if evt.get('type') == 'error']
    cuoi = [evt for evt in evs if evt.get('type') == 'final']

    record(
        f"đã chạy lại lượt hai sau khi E2BIG (đếm được {_attempts['n']} lần gọi)",
        _attempts['n'] == 2,
    )
    record(
        "KHÔNG bắn 'Argument list too long' ra người dùng",
        not any('Argument list too long' in str(evt.get('content', '')) for evt in errors),
        [evt.get('content') for evt in errors],
    )
    record(
        'KHÔNG bắn chuỗi OSError thô ra người dùng',
        not any('OSError' in str(evt.get('content', '')) for evt in errors),
        [evt.get('content') for evt in errors],
    )
    record(
        'và người dùng vẫn NHẬN ĐƯỢC câu trả lời (không mất trắng lượt chat)',
        any('Xong rồi nhé' in str(evt.get('content', '')) for evt in cuoi),
        [evt.get('content') for evt in cuoi],
    )
finally:
    agy_mod.subprocess.Popen = _real_popen
    agy_mod.find_antigravity_cli = _real_find


# Part 4, source canary: nobody may change the cap measurement back to len().
_agy_src = Path(SERVER, 'antigravity_cli.py').read_text(encoding='utf-8')
_chooser_src = _agy_src.split('def _chon_duong', 1)[1].split('\n    async def', 1)[0]
record(
    'CANARY: _chon_duong đo bằng _do_dai_argv, không phải len()',
    '_do_dai_argv(full)' in _chooser_src and 'len(full)' not in _chooser_src,
)
record(
    'CANARY: lượt argv được giữ lỗi lại để còn đường lùi',
    'self._mot_luot(opening, prompt, route, outcome, True)' in _agy_src,
)
record('CANARY: có nhánh chạy lại khi vượt trần argv', "outcome.get('qua_tran_argv')" in _agy_src)

print()
if _failures:
    print(f'FAIL {len(_failures)}: ' + '; '.join(_failures))
    raise SystemExit(1)
print('TẤT CẢ PASS')
