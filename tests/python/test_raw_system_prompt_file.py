"""A raw (chat-only) system prompt travels through a file, never as one giant argv entry.

    python tests/run.py raw_system_prompt_file

Linux limits a SINGLE command-line argument to MAX_ARG_STRLEN = 131,072 bytes. The chat-only
Claude Code path (dedicated bots, `tiet_kiem=True`) used to pass the entire system prompt as
`--system-prompt <text>`, so a bot with a ~120 KB agent file plus per-turn context failed
every turn with "[Errno 7] Argument list too long" and its customer never got an answer.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-rawsp-'))

import claude_sdk_engine as eng  # noqa: E402
import main  # noqa: E402

_failures = []


def expect(label, passed, note=None):
    detail = '' if passed or note is None else f'  [{note}]'
    print(('ok   ' if passed else 'FAIL ') + label + detail)
    if not passed:
        _failures.append(label)


def utf8_len(value):
    return len(str(value).encode('utf-8'))


def raw_engine(prompt):
    engine = eng.ClaudeSDK(system_prompt=prompt, cwd=str(ROOT), tag='test-raw')
    engine.system_prompt_raw = True
    return engine


MAX_ARG_STRLEN = 131072
# Vietnamese text: many characters cost 2 or 3 bytes, which is how the real file got so big.
huge_prompt = 'Mục 4: câu mẫu trả lời khách hàng, giữ giọng thân thiện. ' * 4000
expect(
    'fixture is over the Linux single-argument cap',
    utf8_len(huge_prompt) > MAX_ARG_STRLEN,
    utf8_len(huge_prompt),
)

expect('installed SDK supports the file type', main._sdk_has_system_prompt_file())

main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
sub_stream = main_source[main_source.find('def _claude_sub_stream(') :]
expect(
    'the chat-only path wraps its raw engine',
    '_raw_prompt_through_file(cli)' in sub_stream[: sub_stream.find('return _claude_sub_doc(')],
)

engine = raw_engine(huge_prompt)
main._raw_prompt_through_file(engine)
options = engine._options()
system_prompt = options.system_prompt
expect(
    'raw prompt is passed as a file',
    isinstance(system_prompt, dict) and system_prompt.get('type') == 'file',
    type(system_prompt),
)
prompt_path = system_prompt.get('path', '') if isinstance(system_prompt, dict) else ''
expect(
    'file holds the exact prompt',
    bool(prompt_path) and open(prompt_path, encoding='utf-8').read() == huge_prompt,
)
expect(
    'raw path stays raw: no claude_code preset, no append file',
    'append-system-prompt-file' not in (getattr(options, 'extra_args', None) or {}),
)
expect('file is tracked for cleanup after the turn', prompt_path in engine._tmp_files)

# Build the exact command the SDK would spawn; no single argument may exceed the kernel cap.
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport  # noqa: E402

transport = SubprocessCLITransport(prompt='xin chào', options=options)
# CI has no `claude` binary. The path is only resolved at connect(); here only the args matter.
transport._cli_path = transport._cli_path or 'claude'
command = transport._build_command()
longest_arg = max(utf8_len(arg) for arg in command)
expect('no argv entry crosses MAX_ARG_STRLEN', longest_arg < MAX_ARG_STRLEN, longest_arg)


def flag_value(flag):
    """Value of `flag` in the command, whether given as `--flag value` or `--flag=value`.

    SDK 0.2.190 joins an option and its value into one argument; older versions use two.
    """
    for position, arg in enumerate(command):
        if arg == flag and position + 1 < len(command):
            return command[position + 1]
        if str(arg).startswith(flag + '='):
            return str(arg)[len(flag) + 1 :]
    return None


expect(
    'command uses --system-prompt-file',
    flag_value('--system-prompt-file') == prompt_path,
    flag_value('--system-prompt-file'),
)
expect('command does not inline the prompt', not any(huge_prompt in str(arg) for arg in command))

engine._cleanup_tmp()
expect('cleanup removes the temp file', not os.path.exists(prompt_path))

# Fallback: an SDK without the file type keeps the old inline behaviour rather than breaking.
real_support_check = main._sdk_has_system_prompt_file
main._sdk_has_system_prompt_file = lambda: False
try:
    legacy = raw_engine('short prompt')
    main._raw_prompt_through_file(legacy)
    expect('old SDK: inline string fallback', legacy._options().system_prompt == 'short prompt')
finally:
    main._sdk_has_system_prompt_file = real_support_check

# The wrapper is attached per instance; the class method stays the audited one (trial
# discovery pins its AST), so other engines are unaffected.
untouched = eng.ClaudeSDK(system_prompt='x', cwd=str(ROOT), tag='test-raw')
expect(
    'class _options is untouched, other engines keep it',
    vars(eng.ClaudeSDK)['_options'].__module__ == 'claude_sdk_engine'
    and '_options' not in vars(untouched)
    and '_options' in vars(engine),
)

print(('\n%d FAIL' % len(_failures)) if _failures else '\nTat ca OK')
raise SystemExit(1 if _failures else 0)
