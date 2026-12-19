"""Share pages must not hang on a line that starts with "|" but is not a table.

    python tests/run.py share_render_lone_pipe

Share pages are public, and md_to_html used to loop forever on a note such as
"xin chao\\n| a\\nhet": the table branch rejected the line, the paragraph branch refused to take it,
and the loop index never moved. Each case runs in a child process with a timeout, so a regression
fails this test instead of hanging CI.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import subprocess
import sys

_errors = []


def check(name, ok):
    print(('OK  ' if ok else 'FAIL') + ' ' + name)
    if not ok:
        _errors.append(name)


_CHILD = (
    'import sys, json; sys.path.insert(0, %r); import share_render as m; '
    'sys.stdout.buffer.write(json.dumps(m.md_to_html(json.loads(sys.stdin.read()))).encode())'
    % str(SERVER)
)


def render(src, timeout=20):
    """Render in a child process; None means it did not finish in time."""
    try:
        r = subprocess.run(
            [sys.executable, '-c', _CHILD],
            input=json.dumps(src),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return None
    if r.returncode != 0:
        return 'ERROR: ' + r.stderr[-500:]
    return json.loads(r.stdout)


CASES = {
    'xin chao\n| a\nhet': '<p>xin chao</p>\n<p>| a<br>het</p>',
    '| a': '<p>| a</p>',
    '| a\n-|-': '<p>| a<br>-|-</p>',
    'chữ\n|\nchữ': '<p>chữ</p>\n<p>|<br>chữ</p>',
    'x\n# \ny': '<p>x</p>\n<p>#<br>y</p>',
}
for src, want in CASES.items():
    got = render(src)
    check('renders without hanging: %r' % src, got is not None)
    check('lone line becomes a plain paragraph: %r' % src, got == want)

table = render('| a | b |\n|---|---|\n| 1 | 2 |\n\nsau')
check('a real table still renders as a table', table is not None and table.startswith('<table'))
check('text after the table is still a paragraph', table is not None and table.endswith('<p>sau</p>'))

print()
if _errors:
    print(f'FAILED {len(_errors)}: ' + '; '.join(_errors[:6]))
    sys.exit(1)
print('All green.')
