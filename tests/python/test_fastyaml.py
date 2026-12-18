"""fastyaml (the C loader) must give EXACTLY what yaml.safe_load (the pure Python loader) gives.

    python tests/run.py fastyaml     (no network)

This is the safety net for swapping the YAML loader. The loader sits on the frontmatter path of
EVERY skill, agent, workflow, plugin and note, so a faster loader that is subtly wrong breaks
things widely and silently. The comparison runs over the repo's own real files rather than
made-up samples, plus a handful of edge cases where the two loaders tend to disagree.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import re
import sys
from pathlib import Path


try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import yaml  # noqa: E402  - the pure Python loader is the reference
import fastyaml  # noqa: E402

_failures = []


def expect(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _failures.append(name)


def reference_load(stream):
    """Force the pure Python SafeLoader, whatever PyYAML would pick by default."""
    return yaml.load(stream, Loader=yaml.SafeLoader)


# Where real YAML lives in the repo: (glob patterns, folder).
CORPUS_SOURCES = (
    (('**/SKILL.md',), ROOT / 'system'),
    (('**/plugin.yaml',), ROOT / 'system'),
    (('**/SKILL.md', '**/plugin.yaml'), ROOT / 'brains'),
    (('**/*.md',), ROOT / 'brains'),
)
CORPUS_LIMIT = 400  # plenty to be representative without making the test take minutes

# Inputs where C and Python loaders have been known to drift apart.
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
    found = []
    for patterns, folder in CORPUS_SOURCES:
        if not folder.is_dir():
            continue
        for pattern in patterns:
            found.extend(folder.glob(pattern))
    return sorted(set(found))[:CORPUS_LIMIT]


def yaml_part(path: Path):
    """The raw YAML between the two --- lines, the whole file for .yaml, else None."""
    try:
        text = path.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return None
    if path.suffix in ('.yaml', '.yml'):
        return text
    if not text.startswith('---'):
        return None
    pieces = text.split('---', 2)
    return pieces[1] if len(pieces) >= 3 else None


def load_or_marker(loader, text):
    try:
        return loader(text)
    except yaml.YAMLError:
        return PARSE_ERROR


def check_libyaml_present():
    # A hard FAIL rather than a mere warning: without libyaml on the deploy machine the whole point
    # of this change is gone, and that must be known at once, not guessed at.
    expect(
        'libyaml có mặt (fastyaml.HAS_C) - nếu FAIL thì mất sạch phần tăng tốc',
        fastyaml.HAS_C is True,
    )


def check_real_corpus():
    compared = 0
    mismatched = []
    wrong_exception = []
    for path in collect_corpus():
        text = yaml_part(path)
        if text is None or not text.strip():
            continue
        try:
            expected = reference_load(text)
        except yaml.YAMLError:
            # The reference already rejects it, so fastyaml may accept or reject as it likes, as
            # long as it does not raise some OTHER kind of error. Noted, not counted as a mismatch.
            try:
                fastyaml.safe_load(text)
            except yaml.YAMLError:
                pass
            except Exception as error:
                wrong_exception.append(f'{path.name}: {type(error).__name__}')
            continue
        compared += 1
        if fastyaml.safe_load(text) != expected:
            mismatched.append(path.name)

    expect(
        f'đối chiếu {compared} frontmatter thật trong repo: khớp tuyệt đối'
        + (f' (LỆCH: {mismatched[:5]})' if mismatched else ''),
        not mismatched,
    )
    expect(
        'file YAML hỏng không đổi loại ngoại lệ'
        + (f' ({wrong_exception[:3]})' if wrong_exception else ''),
        not wrong_exception,
    )


def check_edge_cases():
    differences = []
    for label, text in EDGE_CASES.items():
        expected = load_or_marker(reference_load, text)
        actual = load_or_marker(fastyaml.safe_load, text)
        if actual != expected:
            differences.append(f'{label}: {actual!r} != {expected!r}')
    expect(
        '14 góc hiểm cho kết quả giống nhau' + (f' (SAI: {differences})' if differences else ''),
        not differences,
    )


class AlwaysRejectingLoader(yaml.SafeLoader):
    def __init__(self, *a, **k):
        raise yaml.YAMLError('giả lập bộ nạp C chê')


def check_python_fallback():
    """Pretend the C loader rejects input the Python loader accepts: fastyaml must quietly return
    the Python result instead of raising."""
    real_loader = fastyaml._CLoader
    try:
        fastyaml._CLoader = AlwaysRejectingLoader
        recovered = fastyaml.safe_load('name: cuu duoc\nn: 3\n')
        expect(
            'bộ nạp C chê thì rơi về bộ nạp Python, không ném ra ngoài',
            recovered == {'name': 'cuu duoc', 'n': 3},
        )
    finally:
        fastyaml._CLoader = real_loader
    expect('khôi phục lại bộ nạp C sau khi giả lập', fastyaml._CLoader is real_loader)


def check_no_bare_safe_load():
    """Server modules (tests aside) must all go through fastyaml."""
    stragglers = []
    for path in sorted(SERVER.glob('*.py')):
        if path.name.startswith('test_') or path.name == 'fastyaml.py':
            continue
        source = path.read_text(encoding='utf-8', errors='replace')
        if re.search(r'(^|[^a-z])yaml\.safe_load', source):
            stragglers.append(path.name)
    expect(
        'không module nguồn nào còn gọi yaml.safe_load trần'
        + (f' (còn: {stragglers})' if stragglers else ''),
        not stragglers,
    )


check_libyaml_present()
check_real_corpus()
check_edge_cases()
check_python_fallback()
check_no_bare_safe_load()

print()
if _failures:
    print(f'FAIL {len(_failures)} test: ' + ', '.join(_failures))
    sys.exit(1)
print('TẤT CẢ PASS')
