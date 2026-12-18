"""Page-load scripts served as one bundle, minified files cached on disk, gzip computed once.

    python tests/run.py static_bundle      (no network)

The owner timed a slow first open of the Partners page: about 110 separate script requests on
load, and after every restart the pure-Python minifier ran over every file again while holding
the GIL. Pinned below: which script tags get bundled, that a bundle keeps file order and contains a
broken file (via the inline fallback), the line table error reports rely on, the naota-fresh
swap, and the disk cache that lets a restart skip the minifier."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import ast
import gzip
import json
import subprocess
import shutil
from pathlib import Path

import static_bundle
import tinh_gon


def page_with(*tags: str) -> str:
    body = '\n'.join(tags)
    return f'<html><head></head><body>\n{body}\n</body></html>'


def script_tag(rel: str, crc: str) -> str:
    return f'<script src="/static/{rel}?v={crc}"></script>'


def make_dashboard(folder: Path, files: dict) -> Path:
    for rel, text in files.items():
        target = folder / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding='utf-8')
    return folder


def served_crc(dashboard: Path, rel: str) -> str:
    return tinh_gon.ban_phuc_vu(dashboard / rel, rel)[1]


def fingerprinted_tag(dashboard: Path, rel: str) -> str:
    return script_tag(rel, served_crc(dashboard, rel))


def test_runs_break_only_on_scripts_that_execute_in_place():
    html = page_with(
        script_tag('a.js', '1'),
        script_tag('b.js', '2'),
        '<script>window.x = 1;</script>',  # inline code ends a run
        script_tag('c.js', '3'),
        '<script id="naota-lazy" type="application/json">{"g": []}</script>',  # JSON data: no break
        '<!-- <script>commented out</script> -->',  # inside a comment: ignored
        '<script src="/static/m.js?v=4" defer></script>',  # deferred, so it is not in the way
        script_tag('d.js', '5'),
        '<script src="/static/freshness.js"></script>',  # no ?v= fingerprint: left alone, breaks
        script_tag('e.js', '6'),
    )
    runs = [[entry[2] for entry in run] for run in static_bundle.find_runs(html)]
    # e.js stands alone after the break, and a single file is not worth bundling.
    assert runs == [['a.js', 'b.js'], ['c.js', 'd.js']]


def test_apply_replaces_a_run_with_one_tag_at_its_last_place(tmp_path, monkeypatch):
    monkeypatch.setenv('NAOTA_BUNDLE', '1')
    dash = make_dashboard(
        tmp_path,
        {'a.js': 'var A = 1;\n', 'b.js': '// note\nvar B = A + 1;\n', 'c.js': 'var C = 3;'},
    )
    lone_tag = fingerprinted_tag(dash, 'c.js')
    html = page_with(
        fingerprinted_tag(dash, 'a.js'),
        '<div id=x></div>',
        fingerprinted_tag(dash, 'b.js'),
        '<script>inline()</script>',
        lone_tag,
    )
    rendered, fresh = static_bundle.apply(html, dash)
    before_fallback = rendered.split('<script>(function(i,L)')[0]
    assert 'a.js?v=' not in before_fallback  # a.js survives only in the fallback's file list
    bundle_at = rendered.index('/static/_bundle/')
    assert rendered.index('<div id=x></div>') < bundle_at  # the bundle took b.js's spot
    assert bundle_at < rendered.index('<script>inline()</script>')
    assert lone_tag in rendered  # c.js, alone after the inline script, is untouched

    bundle_names = [name for name, crc in fresh.items() if crc]
    assert len(bundle_names) == 1 and bundle_names[0].startswith('_bundle/')
    assert fresh['a.js'] is None and fresh['b.js'] is None and 'c.js' not in fresh
    body, gzipped, crc = static_bundle.get(bundle_names[0])
    assert fresh[bundle_names[0]] == crc and gzip.decompress(gzipped) == body
    assert f'/static/{bundle_names[0]}?v={crc}' in rendered


def test_a_file_changed_since_its_fingerprint_keeps_its_run_unbundled(tmp_path, monkeypatch):
    monkeypatch.setenv('NAOTA_BUNDLE', '1')
    dash = make_dashboard(tmp_path, {'a.js': 'var A = 1;\n', 'b.js': 'var B = 2;\n'})
    html = page_with(script_tag('a.js', '00000000'), fingerprinted_tag(dash, 'b.js'))
    rendered, fresh = static_bundle.apply(html, dash)
    assert rendered == html and fresh == {}


def test_switch_off(tmp_path, monkeypatch):
    monkeypatch.setenv('NAOTA_BUNDLE', '0')
    dash = make_dashboard(tmp_path, {'a.js': 'var A=1;', 'b.js': 'var B=2;'})
    html = page_with(fingerprinted_tag(dash, 'a.js'), fingerprinted_tag(dash, 'b.js'))
    assert static_bundle.apply(html, dash) == (html, {})


def test_bundle_counts_files_and_maps_lines_back():
    sources = {
        'a.js': b'var a = 1;\nvar a2 = 2;\n',
        'b.js': b'// no trailing newline\nvar b = 3;',
        'c.js': b"'use strict';\nvar c = 4;\n",
    }
    body, crc, ident, line_table = static_bundle.build(list(sources.items()))
    bundle_lines = body.decode().split('\n')
    # The counter line goes first so no file's "use strict" turns into the bundle's prologue.
    assert bundle_lines[0].startswith('window.__naotaBundle=')
    for first_line, rel in line_table:
        original = sources[rel].decode().splitlines()
        assert bundle_lines[first_line - 1 : first_line - 1 + len(original)] == original, rel
    assert body.decode().rstrip().endswith(f'window.__naotaBundle["{ident}"]=3;')


NODE_HARNESS = """
const vm = require('vm');
function run(bundle) {{
  const written = [], log = [];
  const ctx = {{ log, document: {{ write: s => written.push(/src="([^"]+)"/.exec(s)[1]) }} }};
  ctx.window = ctx;
  vm.createContext(ctx);
  if (bundle !== null) {{ try {{ vm.runInContext(bundle, ctx); }} catch (e) {{}} }}
  vm.runInContext({inline}, ctx);
  return {{ log, written }};
}}
const bundle = {bundle};
console.log(JSON.stringify([run(bundle), run(null), run(bundle.replace("throw new Error('boom');", ""))]));
"""


def test_bundle_and_fallback_behave_like_separate_files(tmp_path):
    """Execute the bundle and its inline fallback under node. A throwing file costs only itself;
    a bundle that never ran (syntax error, missing) makes the fallback load every file; a clean
    run makes it load nothing."""
    node = shutil.which('node')
    if not node:
        return
    sources = [
        ('a.js', b"log.push('a');\n"),
        ('b.js', b"log.push('b'); throw new Error('boom');\n"),
        ('c.js', b"log.push('c');\n"),
    ]
    body, _crc, ident, _table = static_bundle.build(sources)
    fallback_tag = static_bundle._fallback(ident, ['/a.js', '/b.js', '/c.js'])
    fallback_js = fallback_tag[len('<script>') : -len('</script>')]
    harness = NODE_HARNESS.format(inline=json.dumps(fallback_js), bundle=json.dumps(body.decode()))
    result = subprocess.run([node, '-e', harness], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    thrown, missing, clean = json.loads(result.stdout)
    assert thrown == {'log': ['a', 'b'], 'written': ['/c.js']}
    assert missing == {'log': [], 'written': ['/a.js', '/b.js', '/c.js']}
    assert clean == {'log': ['a', 'b', 'c'], 'written': []}


def test_minified_output_survives_a_restart_and_unused_entries_are_pruned(tmp_path, monkeypatch):
    cache_dir = tmp_path / 'cache'
    dash = make_dashboard(
        tmp_path / 'dash',
        {'x.js': '// comment\nvar x = 1;\n', 'y.css': '/* c */ a { color: red; }'},
    )
    monkeypatch.setattr(tinh_gon, '_DISK_USED', set())
    tinh_gon.set_cache_dir(cache_dir)

    def serve(rel):
        return tinh_gon.ban_phuc_vu(dash / rel, rel)

    try:
        first_js = serve('x.js')
        serve('y.css')
        assert len(list(cache_dir.iterdir())) == 2
        (cache_dir / 'stale.js').write_bytes(b'old')

        # Simulate a restart: in-memory caches are empty and minifying again is an error.
        tinh_gon._NHO.clear()
        monkeypatch.setattr(tinh_gon, '_DISK_USED', set())

        def refuse_minify(*_args):
            raise AssertionError('minified again')

        monkeypatch.setattr(tinh_gon, 'nen_js', refuse_minify)
        monkeypatch.setattr(tinh_gon, 'nen_css', refuse_minify)
        assert serve('x.js') == first_js
        serve('y.css')
        assert tinh_gon.prune_disk_cache() == 1 and not (cache_dir / 'stale.js').exists()
        body, gzipped, crc = tinh_gon.gzip_of(dash / 'x.js', 'x.js')
        assert (body, crc) == first_js and gzip.decompress(gzipped) == body
    finally:
        tinh_gon._DISK_DIR = None
        tinh_gon._NHO.clear()


def test_main_wires_the_bundle_the_warm_up_and_the_precompressed_files():
    main_py = (SERVER / 'main.py').read_text(encoding='utf-8')
    root_handler = main_py.split('async def root()', 1)[1].split('\n@app.', 1)[0]
    assert 'to_thread(static_bundle.apply, html, DASHBOARD_PATH)' in root_handler
    assert root_handler.index('static_bundle.apply') < root_handler.index('id="naota-fresh"')
    assert 'tinh_gon.set_cache_dir(' in main_py and 'static_bundle.warm' in main_py
    assert 'static_bundle.get(str(path).replace(' in main_py and 'tinh_gon.gzip_of' in main_py


def find_function(path: Path, name: str):
    tree = ast.parse(path.read_text(encoding='utf-8'))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    raise AssertionError(name)


SYNC_MAIN_HANDLERS = (
    'background_active',
    'inbox_list',
    'vault_check',
    'list_workflows',
    'voice_call_route',
    'voice_ear_route',
    'pet_menu_get',
    'ui_order_get',
    'notifications_read_get',
)


def test_partners_page_reads_leave_the_event_loop():
    """Reads fired when the Partners page opens that touch files or SQLite are plain `def`, so
    FastAPI runs them on a worker thread rather than the event loop every other request (static
    files too) is waiting on."""
    resonance_handler = find_function(SERVER / 'resonance_api.py', 'resonance_agents')
    assert isinstance(resonance_handler, ast.FunctionDef)
    for name in SYNC_MAIN_HANDLERS:
        assert isinstance(find_function(SERVER / 'main.py', name), ast.FunctionDef), name
    compress_py = (SERVER / 'nen_phan_hoi.py').read_text(encoding='utf-8')
    assert 'await asyncio.to_thread(gzip.compress' in compress_py
    graph_py = (SERVER / 'routes' / 'graph.py').read_text(encoding='utf-8')
    assert 'await asyncio.to_thread(json.dumps' in graph_py


if __name__ == '__main__':
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
