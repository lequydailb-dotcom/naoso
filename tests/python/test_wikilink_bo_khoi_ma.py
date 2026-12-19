"""Bash `[[ ... ]]` is NOT a wikilink, and one broken link end must not take the graph down.

    python tests/run.py wikilink_bo_khoi_ma

Real incident: right after a coding skill pack went into a brain, the chat pane kept throwing

    Error: node not found: ! "$command_file" =~ \\.md$

That came from a bash line inside a skill: `[[ ! "$command_file" =~ \\.md$ ]]`. Bash uses
`[[ ... ]]` for tests, exactly Obsidian's wikilink syntax. Naota's link scanner read the raw text,
so it invented a "note" named after that snippet, sent it to the browser as a link end, and
force-graph threw on every frame until the graph died.

Why only the LIVE path blew up: `build_graph` (the full rebuild) escaped by luck, since it only
links names that match a REAL note. The live update in `routes/graph.py::_node_payload` sent
everything it found. So the bug lay dormant for a long time, waiting for a file with bash in it.

Fixed on two levels: the server stops sending junk (code blocks are stripped before scanning),
and the browser stops trusting blindly (it only links to nodes that exist). The second level
matters on its own: a note hidden from the graph for having no links also leaves a link end
pointing at nothing, and one dangling end must never kill the whole graph.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import re

from graph_builder import bo_khoi_ma, doc_wikilink  # noqa: E402

_fails = []


def check(name, cond, extra=None):
    note = '' if cond or extra is None else f'  [{extra}]'
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        _fails.append(name)


def links_in(text):
    return list(doc_wikilink(text))


def read_repo_file(*parts):
    with open(os.path.join(ROOT, *parts), encoding='utf-8') as handle:
        return handle.read()


# ---- 1. Real wikilinks are read, every kind of code is dropped ----
MIXED_NOTE = (
    'Xem [[ghi chu that]] và [[thu muc/note khac|bí danh]] và [[co neo#muc]].\n'
    '\n'
    '```bash\n'
    'if [[ ! "$command_file" =~ \\.md$ ]]; then echo loi; fi\n'
    '[[ -d "$dir" ]] && echo co\n'
    '```\n'
    '\n'
    'Trong dòng: `[[ -z "$x" ]]` cũng không tính.\n'
    '\n'
    '~~~sh\n'
    '[[ -f "$p" ]] || exit 1\n'
    '~~~\n'
    '\n'
    'Còn [[cai nay]] thì tính.\n'
)
found = links_in(MIXED_NOTE)


def none_contain(*fragments):
    return not any(fragment in link for link in found for fragment in fragments)


check(
    'keeps every REAL wikilink (4, including alias and anchor forms)',
    found == ['ghi chu that', 'note khac', 'co neo', 'cai nay'],
    found,
)
check(
    'CANARY: bash tests inside ``` fences are no longer taken for links',
    none_contain('command_file', '$dir'),
)
check('~~~ fences are stripped too, not only ```', none_contain('-f "$p"'))
check('inline code (backticks) is stripped too', none_contain('-z'))

# The exact line from the incident.
check(
    'the line from the incident yields no link end at all',
    links_in('```\n[[ ! "$command_file" =~ \\.md$ ]]\n```') == [],
)

# ---- 2. Ordinary notes behave as before ----
check('a note without code reads as before', links_in('a [[mot]] b [[hai]]') == ['mot', 'hai'])
check('empty text and None do not crash', links_in('') == [] and links_in(None) == [])
check(
    'bo_khoi_ma leaves code-free text untouched',
    bo_khoi_ma('chi la chu thuong') == 'chi la chu thuong',
)
check(
    'a wikilink OUTSIDE a code block survives in a file that has one',
    'van giu' in links_in('```\ncode\n```\n[[van giu]]'),
)

# ---- 3. Both scanning paths share the one scanner ----
builder_source = read_repo_file('server', 'graph_builder.py')
route_source = read_repo_file('server', 'routes', 'graph.py')
# build_graph reads files through its cache (_parse_file) but still calls doc_wikilink.
check(
    'build_graph uses doc_wikilink',
    'targets = list(dict.fromkeys(doc_wikilink(fh.read())))' in builder_source,
)
check(
    'the live path (_node_payload) uses doc_wikilink as well',
    'for t in doc_wikilink(content):' in route_source,
)
# The raw regex may run in EXACTLY ONE place: inside doc_wikilink, after code is stripped. A second
# raw scan anywhere brings this bug straight back on that path.
check(
    'CANARY: routes/graph.py no longer runs the raw regex itself', 'WIKILINK_RE' not in route_source
)
raw_scans = len(re.findall(r'WIKILINK_RE\.finditer', builder_source))
check(
    'CANARY: graph_builder runs the raw regex EXACTLY ONCE (inside doc_wikilink)',
    raw_scans == 1,
    raw_scans,
)
check(
    'and that single scan runs AFTER code blocks are stripped',
    re.search(r'WIKILINK_RE\.finditer\(bo_khoi_ma\(text\)\)', builder_source) is not None,
)

# ---- 4. The browser never links to a node that does not exist ----
graph_js = read_repo_file('dashboard', 'graph.js')
check(
    'addOrUpdate collects the existing node ids before linking',
    'const existing = new Set(data.nodes.map((other) => other.id));' in graph_js,
)
check(
    'a link end pointing at nothing is SKIPPED, not pushed into the graph',
    re.search(r'if \(!existing\.has\(targetId\)\) continue;', graph_js) is not None,
)

print(('\n%d FAIL' % len(_fails)) if _fails else '\nTat ca OK')
raise SystemExit(1 if _fails else 0)
