"""Two unrelated fixes shipped together: duplicate Wiki pages, and a slow first load after updates.

    python tests/run.py wiki_chong_trung

Part A, duplicate pages. Deduplication has three layers. The one that catches a page meaning the
same CONCEPT is the model itself (it reads the page list and answers `same_as`); the two Python
layers only catch what slips past. Each layer leaked in its own way:

- The model could not see the whole list. `_read_index` took index.md and kept only the first
  6000 characters, yet `_merge_wiki_index` appends new rows at the END, so the newest pages (the
  ones most likely to be written again) were exactly what got cut. With rows of about 97
  characters, a brain of 203 notes showed the model roughly 30% of them.
- When the model did spot the duplicate, the code lost the answer: it joined the raw name into a
  path and asked `.exists()`. A different accent, a different case, or a page in a subfolder gave
  False, and a fresh page was written without a word.
- The last net ignored subfolders: `_wiki_dupe` globbed `*.md` without recursion, although the
  same file already used `rglob` elsewhere and the vault tells users to split thick topics into
  subfolders.

Part B, slow load. Measured: 42 static files, 1,631 KB, sent uncompressed. Since `root()` stamped
`?v=<version>` on all of them, every VERSION bump changed 42 URLs at once, the `immutable` cache
missed on all of them and the browser fetched the full 1.6 MB again.

The trap this file guards against: turning on `GZipMiddleware` for the whole app makes Starlette
buffer streaming responses. On an SSE stream of 5 chunks spaced 0.3 s apart, the chunks arrived at
0.01 / 0.31 / 0.61 / 0.91 / 1.21 s without compression and all together at 1.50 s with it. Naota
has four text/event-stream endpoints, so global compression would leave the chat blank until the
whole answer is done, a far worse bug than the one it fixes.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import re
import sys
import tempfile
from pathlib import Path

STATE_DIR = tempfile.mkdtemp(prefix='naota-wikidup-')
os.environ.setdefault('NAOTA_STATE_DIR', STATE_DIR)

import learn  # noqa: E402
import main as main_mod  # noqa: E402

failed_names = []


def check(label, passed, detail=''):
    suffix = ''
    if detail and not passed:
        suffix = '  [' + str(detail)[:300] + ']'
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failed_names.append(label)


def read_text(path):
    return path.read_text(encoding='utf-8')


BRAIN = str(Path(STATE_DIR) / 'brain')
WIKI = Path(BRAIN) / 'Wiki'
WIKI.mkdir(parents=True, exist_ok=True)


def write_note(relative_name, body='noi dung', aliases=None):
    """Create one Wiki page with a minimal front matter, aliases included when given."""
    header = ['---', 'type: wiki']
    if aliases:
        header.append('aliases: [' + ', '.join(aliases) + ']')
    header.append('---')
    target = WIKI / relative_name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text('\n'.join(header) + '\n' + body + '\n', encoding='utf-8')
    return target


feature = learn.LearnFeature(
    learn.LearnDeps(
        build_system_prompt=lambda brain: 'SYS',
        brain_root=lambda brain: brain,
        brain_memory_dir=lambda brain: Path(brain) / 'Memory',
        resolve_subfolder=lambda root, pattern, fallback: str(Path(root) / 'Wiki'),
        aux_model=lambda: None,
        atomic_write_text=lambda path, text: Path(path).write_text(text, encoding='utf-8'),
        sessions_store=None,
        state_dir=Path(STATE_DIR),
        readonly_tools=['Read', 'Glob', 'Grep'],
    )
)


def finds(catalog, name):
    return feature._wiki_trung(catalog, name) is not None


# ---- 1. The page catalog sees subfolders and aliases ----
for page, page_aliases in (
    ('Phễu bán hàng 8+2.md', None),
    ('Marketing/Value Proposition Design.md', ['VPD', 'Canvas giá trị']),
    ('index.md', None),
    ('log.md', None),
    ('_open-questions.md', None),
):
    write_note(page, aliases=page_aliases)

catalog = feature._wiki_muc_luc(WIKI)

# The old non-recursive glob missed every page in a subfolder, no matter what.
check('a page inside a SUBFOLDER is found', finds(catalog, 'Value Proposition Design'))
check('a page at the Wiki root is found', finds(catalog, 'Phễu bán hàng 8+2'))
# ingest-source always writes aliases, but nothing used to read them.
check('found through an abbreviated ALIAS', finds(catalog, 'VPD'))
check('found through a Vietnamese ALIAS', finds(catalog, 'Canvas giá trị'))
check(
    'index, log and _open-questions are left out',
    not finds(catalog, 'index')
    and not finds(catalog, 'log')
    and not finds(catalog, 'open-questions'),
)

# ---- 2. Loose matching, fenced off by numbers ----
check(
    'exact match after normalizing (accents dropped, lowercased)',
    finds(catalog, 'PHỄU BÁN HÀNG 8+2'),
)
check('loose match survives small spacing differences', finds(catalog, 'Phễu bán hàng 8 + 2'))

# Names that differ only by a number are never the same document; loose matching without this
# fence would merge exactly the papers people most need to tell apart.
write_note('IFRS 7.md')
write_note('Nghị định 254.md')
numbered_catalog = feature._wiki_muc_luc(WIKI)
check('IFRS 9 is NOT a duplicate of IFRS 7', not finds(numbered_catalog, 'IFRS 9'))
check(
    'Nghị định 255 is NOT a duplicate of Nghị định 254',
    not finds(numbered_catalog, 'Nghị định 255'),
)
check('IFRS 7 still matches itself', finds(numbered_catalog, 'IFRS 7'))
# Sharing a word or two is not enough when the meaning is different.
check('an unrelated concept does not match', not finds(numbered_catalog, 'Email marketing'))

# ---- 3. The list given to the prompt comes from the FILES, newest pages included ----
listing = feature._read_index(BRAIN)
check('the listing has the root page', 'Phễu bán hàng 8+2' in listing, listing[:200])
# Reading index.md only knew pages the learning loop wrote itself; pages from ingest-source or
# written by hand were invisible.
check(
    'the listing has the subfolder page (index.md alone never knew it)',
    'Marketing/Value Proposition Design' in listing,
    listing[:300],
)
check(
    'index, log and _open-questions are not listed',
    '\n- index\n' not in listing and '\n- log\n' not in listing,
)

# The heart of part A: cutting the head while new rows land at the tail threw away the newest
# pages. Write enough long, realistic names to really pass the cap, then read the listing again.
for number in range(1400):
    write_note(f'Chu de nghiep vu chi tiet so {number:04d}.md')
long_listing = feature._read_index(BRAIN)
check(
    'past the cap it SAYS the list was shortened instead of cutting silently',
    'còn' in long_listing and 'không liệt kê hết' in long_listing,
    long_listing[-200:],
)
cap = learn.LearnFeature.WIKI_INDEX_MAX
check(f'stays within the {cap} character cap', len(long_listing) <= cap + 200, len(long_listing))
# Names only, so the same budget fits far more pages than rows with descriptions.
listed = long_listing.count('\n- ')
check(
    'fits more than 200 names in the budget (6000 chars used to hold ~62 rows)',
    listed > 200,
    listed,
)

print('')

# ---- 4. Part B: static files are compressed, gated by PATH ----
main_source = read_text(SERVER / 'main.py')

check('a compression middleware exists for static files', 'class _NenTinh' in main_source)
# The most important canary here: "simplifying" this into a plain add_middleware call silences
# streaming chat. Only a call at the start of a line counts, because the fix's own comment explains
# why that call is forbidden and must be allowed to mention it.
check(
    'CANARY: GZip is NOT enabled app-wide (it would buffer SSE and stall streaming chat)',
    not re.search(r'^app\.add_middleware\(GZipMiddleware', main_source, re.M),
)
check(
    'the gate is the /static/ PATH, not the content type',
    'scope.get("path", "").startswith("/static/")' in main_source,
)
check(
    'the SSE measurement is written down so nobody removes the gate by mistake',
    'all five chunks arrive together' in main_source,
)


def route_through_gate(scope):
    """Send one scope through _NenTinh and record which inner app received it."""
    reached = {'gzip': False, 'thang': False}

    async def plain_app(scope, receive, send):
        reached['thang'] = True

    class RecordingGzip:
        async def __call__(self, scope, receive, send):
            reached['gzip'] = True

    gate = main_mod._NenTinh(plain_app, minimum_size=1024)
    gate._gzip = RecordingGzip()
    asyncio.get_event_loop().run_until_complete(gate(scope, None, None))
    return reached


# Exercise the real routing, not just the source text.
reached = route_through_gate({'type': 'http', 'path': '/static/console.js'})
check('/static/* GOES THROUGH compression', reached['gzip'] and not reached['thang'])
for path in ('/chat/stream', '/usage/bao-cao', '/ollama-local/search', '/settings', '/'):
    reached = route_through_gate({'type': 'http', 'path': path})
    check(f'{path} does NOT go through compression', reached['thang'] and not reached['gzip'])
# A websocket must never be touched, whatever its path looks like.
reached = route_through_gate({'type': 'websocket', 'path': '/ws'})
check('a websocket goes straight through, compression untouched', reached['thang'])

# ---- 5. Part B: cache keys follow each file's FINGERPRINT ----
# Changing the key of all 42 files on a VERSION bump forces 1.6 MB down for a one-line change.
check(
    'root() stamps ?v= with each file fingerprint, not the shared version number',
    'fps.get(hit.group(2)) or ver' in main_source,
    '',
)
check('falls back to the version number when a file cannot be hashed', 'or ver' in main_source)
freshness_source = read_text(ROOT / 'dashboard' / 'freshness.js')
# freshness.js refetches each file to compare contents. With a different key than the page used,
# it would measure the server copy instead of the copy the browser runs, the very trap the
# taiNhuTrang comment in that file warns about.
check(
    'freshness.js uses the SAME fingerprint key as the page, not the version number',
    'const cacheKey = encodeURIComponent(assets[name] || ' in freshness_source
    and "'?v=' + cacheKey" in freshness_source,
)

# ---- 6. Part B: /claude/status must not loop on a long wait ----
cli_source = read_text(SERVER / 'claude_cli.py')
# The old except branch handed back the cached answer without moving the timestamp, so a broken
# claude made every visit to Models spawn a process and wait the full timeout, again and again.
check(
    'there is a NEGATIVE cache for failed checks',
    '_AUTH_LOI' in cli_source and '_AUTH_TTL_LOI' in cli_source,
)
check('the except branch records when it failed', "_AUTH_LOI['ts'] = now" in cli_source)
check(
    'the page render path waits less than the Re-check button',
    'timeout=25 if bo_qua_cache else 8' in cli_source,
)
# Right after signing in, a still-active failure pause would show the stale state for another 30
# seconds, exactly while the user checks whether the sign-in worked.
check('forgetting the cache forgets the negative cache too', "_AUTH_LOI['ts'] = 0.0" in cli_source)

# ---- 7. Part B: the Models page never blocks the screen ----
console_source = read_text(ROOT / 'dashboard' / 'console.js')
cloud_tab = console_source[console_source.index('async function renderModelsCloudTab') :]
cloud_tab = cloud_tab[: cloud_tab.index('\n\tasync function', 10)]
# It still asks /claude/status (card order depends on it, see test_prov_order) but with a time
# limit. A bare call hung forever when `claude` hung, because a stuck fetch never rejects and the
# catch never runs. freshSettings just above has used an AbortController for a long time.
abort_setup = re.search(
    r'const (\w+) = new AbortController\(\);\s*const (\w+) = setTimeout\(\(\) => \1\.abort\(\),',
    cloud_tab,
)
check(
    'the blocking /claude/status call carries an AbortController',
    abort_setup is not None and ('signal: %s.signal' % abort_setup.group(1)) in cloud_tab,
    cloud_tab[:400],
)
check(
    'and the timer is cleared (clearTimeout) so it does not leak',
    abort_setup is not None and ('clearTimeout(%s)' % abort_setup.group(2)) in cloud_tab,
)
# The answer starts as null until it arrives; an unknown state leaves Claude where the server put it.
check(
    'a timeout keeps DRAWING instead of stopping (claudeSt starts as null)',
    re.search(r'let (\w+) = null;[\s\S]*?const claudeOn = !!\(\1 && \1\.connected\);', cloud_tab)
    is not None,
)
# refreshClaudeCard still asks, only in the background and after the first paint.
check(
    'refreshClaudeCard still asks for the status (in the background)',
    '/claude/status' in console_source,
)

print('')
if failed_names:
    print(f'ĐỎ {len(failed_names)} mục')
    sys.exit(1)
print('Tất cả xanh.')
