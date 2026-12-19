"""fastyaml (the C loader) has to return EXACTLY what yaml.safe_load (the pure Python loader) does.

Run: python tests/run.py fastyaml   (no network)

This guards the switch of YAML loader. The loader reads the frontmatter of EVERY skill, agent,
workflow, plugin and note, so a faster loader that is a little bit wrong breaks a lot of things
without a sound. The comparison runs over real files from this repo instead of invented samples,
plus a few edge cases where the two loaders have a habit of disagreeing.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import contextlib
import re
import sys
from itertools import starmap
from pathlib import Path

with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding='utf-8')

import yaml  # noqa: E402  - the pure Python loader is the reference
import fastyaml  # noqa: E402

failures = []


def expect(name, cond):
    print(f"{'ok  ' if cond else 'FAIL'} {name}")
    if not cond:
        failures.append(name)


def reference_load(stream):
    """Always the pure Python SafeLoader, whichever loader PyYAML would choose by itself."""
    return yaml.load(stream, Loader=yaml.SafeLoader)


def suffix(note, items):
    """` (note: items)` for a failing label, nothing when the list is empty."""
    return f' ({note}: {items})' if items else ''


# Where the repo keeps real YAML, as (glob patterns, folder).
CORPUS_SOURCES = (
    (('**/SKILL.md',), ROOT / 'system'),
    (('**/plugin.yaml',), ROOT / 'system'),
    (('**/SKILL.md', '**/plugin.yaml'), ROOT / 'brains'),
    (('**/*.md',), ROOT / 'brains'),
)
CORPUS_LIMIT = 400  # enough to be representative without the test running for minutes

# Inputs on which the C and Python loaders are known to have drifted apart.
EDGE_CASES = {
    'tiếng Việt có dấu': 'name: Viết email cho khách\ndescription: Soạn thư ngỏ\n',
    'chuỗi nhiều dòng dấu |': 'desc: |\n  dòng một\n  dòng hai\n',
    'chuỗi gấp dấu >': 'desc: >\n  câu dài\n  bị gấp\n',
    'nháy đơn trong nháy kép': 'desc: "nó bảo \'ok\' rồi đi"\n',
    'dấu hai chấm trong giá trị': 'url: https://naota.example.com/a:b\n',
    'danh sách lồng': 'tools:\n  - a\n  - b\nmeta:\n  k: v\n',
    'giá trị rỗng': 'description:\nname: x\n',
    'số và bool': 'n: 007\nb: yes\nf: 1.50\nnull_val: ~\n',
    'khoá trùng': 'a: 1\na: 2\n',
    'ký tự đặc biệt trong tên': "name: 'Báo cáo: doanh thu | tháng 7'\n",
    'emoji': 'icon: 📊\nname: thống kê\n',
    'tab lẫn space trong body': 'a: 1\nb:\n  c: 2\n',
    'chuỗi rất dài': 'd: ' + ('x' * 5000) + '\n',
    'frontmatter rỗng': '\n',
}
PARSE_ERROR = '<<YAMLError>>'


def collect_corpus():
    paths = {
        path
        for patterns, folder in CORPUS_SOURCES
        if folder.is_dir()
        for pattern in patterns
        for path in folder.glob(pattern)
    }
    return sorted(paths)[:CORPUS_LIMIT]


def yaml_part(path: Path):
    """The raw YAML between the two --- lines, the whole file for .yaml/.yml, otherwise None."""
    text = None
    with contextlib.suppress(OSError):
        text = path.read_text(encoding='utf-8', errors='replace')
    if text is None or path.suffix in ('.yaml', '.yml'):
        return text
    if text.startswith('---'):
        head = text.split('---', 2)
        if len(head) >= 3:
            return head[1]
    return None


def load_or_marker(loader, text):
    """The loader's result, or PARSE_ERROR when it raises a YAMLError."""
    outcome = PARSE_ERROR
    with contextlib.suppress(yaml.YAMLError):
        outcome = loader(text)
    return outcome


def check_libyaml_present():
    # A hard FAIL, not just a warning: if the deploy machine lacks libyaml the whole speed-up is
    # gone, and that has to be known straight away rather than guessed.
    expect(
        'libyaml có mặt (fastyaml.HAS_C) - nếu FAIL thì mất sạch phần tăng tốc',
        fastyaml.HAS_C is True,
    )


def odd_error(text):
    """For input the reference rejects: fastyaml may accept or reject it, but a failure has to be
    a YAMLError too. Returns the name of any OTHER exception type, else None."""
    try:
        fastyaml.safe_load(text)
    except yaml.YAMLError:
        return None
    except Exception as error:  # noqa: BLE001 - any other type is exactly what we look for
        return type(error).__name__
    return None


def check_real_corpus():
    compared, mismatched, wrong_exception = 0, [], []
    for path in collect_corpus():
        text = yaml_part(path)
        if not (text and text.strip()):
            continue
        expected = load_or_marker(reference_load, text)
        if expected == PARSE_ERROR:
            # Noted when it raises the wrong kind of error, never counted as a mismatch.
            kind = odd_error(text)
            if kind:
                wrong_exception.append(f'{path.name}: {kind}')
            continue
        compared += 1
        if fastyaml.safe_load(text) != expected:
            mismatched.append(path.name)

    expect(
        f'đối chiếu {compared} frontmatter thật trong repo: khớp tuyệt đối'
        + suffix('LỆCH', mismatched[:5]),
        not mismatched,
    )
    expect(
        'file YAML hỏng không đổi loại ngoại lệ'
        + (f' ({wrong_exception[:3]})' if wrong_exception else ''),
        not wrong_exception,
    )


def difference(label, text):
    """A line describing how the two loaders disagree on `text`, or None when they agree."""
    want, got = (load_or_marker(loader, text) for loader in (reference_load, fastyaml.safe_load))
    return None if got == want else f'{label}: {got!r} != {want!r}'


def check_edge_cases():
    differences = [line for line in starmap(difference, EDGE_CASES.items()) if line]
    expect('14 góc hiểm cho kết quả giống nhau' + suffix('SAI', differences), not differences)


class AlwaysRejectingLoader(yaml.SafeLoader):
    """A stand-in C loader that turns down every input."""

    def __init__(self, *args, **kwargs):
        raise yaml.YAMLError('giả lập bộ nạp C chê')


@contextlib.contextmanager
def c_loader(replacement):
    real = fastyaml._CLoader
    fastyaml._CLoader = replacement
    try:
        yield real
    finally:
        fastyaml._CLoader = real


def check_python_fallback():
    """Make the C loader refuse input the Python loader accepts: fastyaml must then hand back the
    Python result quietly instead of raising."""
    with c_loader(AlwaysRejectingLoader) as real_loader:
        expect(
            'bộ nạp C chê thì rơi về bộ nạp Python, không ném ra ngoài',
            fastyaml.safe_load('name: cuu duoc\nn: 3\n') == {'name': 'cuu duoc', 'n': 3},
        )
    expect('khôi phục lại bộ nạp C sau khi giả lập', fastyaml._CLoader is real_loader)


def check_no_bare_safe_load():
    """Every server module (tests aside) has to go through fastyaml."""
    bare_call = re.compile(r'(^|[^a-z])yaml\.safe_load')
    modules = [
        path
        for path in sorted(SERVER.glob('*.py'))
        if not path.name.startswith('test_') and path.name != 'fastyaml.py'
    ]
    stragglers = [
        path.name
        for path in modules
        if bare_call.search(path.read_text(encoding='utf-8', errors='replace'))
    ]
    expect(
        'không module nguồn nào còn gọi yaml.safe_load trần' + suffix('còn', stragglers),
        not stragglers,
    )


for scenario in (
    check_libyaml_present,
    check_real_corpus,
    check_edge_cases,
    check_python_fallback,
    check_no_bare_safe_load,
):
    scenario()

if failures:
    print(f'\nFAIL {len(failures)} test: ' + ', '.join(failures))
    raise SystemExit(1)
print('\nTẤT CẢ PASS')
