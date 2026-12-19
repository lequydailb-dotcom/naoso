"""Scripts loaded with the page come as one bundle, minified files are cached on disk, and gzip
is computed once.

    python tests/run.py static_bundle      (offline)

The owner timed a slow first open of the Partners page: roughly 110 separate script requests,
and after each restart the pure-Python minifier went over every file again while holding the
GIL. What is pinned here: which script tags get bundled; a bundle keeps file order and survives
a broken file (through the inline fallback); the line table that error reports depend on; the
naota-fresh swap; and the disk cache that lets a restart skip the minifier."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import ast
import gzip
import json
import shutil
import subprocess
from pathlib import Path

import static_bundle
import tinh_gon


def html_page(*tags: str) -> str:
    joined = '\n'.join(tags)
    return f'<html><head></head><body>\n{joined}\n</body></html>'


def static_script(rel: str, version: str) -> str:
    return '<script src="/static/' + rel + '?v=' + version + '"></script>'


def write_dashboard(root: Path, files: dict) -> Path:
    for relative, content in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding='utf-8')
    return root


def current_tag(dashboard: Path, rel: str) -> str:
    """The script tag with the fingerprint the server would serve for this file right now."""
    version = tinh_gon.ban_phuc_vu(dashboard / rel, rel)[1]
    return static_script(rel, version)


def test_only_scripts_that_run_in_place_split_a_run():
    page = html_page(
        static_script('a.js', '1'),
        static_script('b.js', '2'),
        '<script>window.x = 1;</script>',  # inline code closes the run
        static_script('c.js', '3'),
        '<script id="naota-lazy" type="application/json">{"g": []}</script>',  # data, no split
        '<!-- <script>commented out</script> -->',  # commented out, ignored
        '<script src="/static/m.js?v=4" defer></script>',  # deferred, does not block
        static_script('d.js', '5'),
        '<script src="/static/freshness.js"></script>',  # no ?v= fingerprint: kept and splits
        static_script('e.js', '6'),
    )
    found = static_bundle.find_runs(page)
    names = [[entry[2] for entry in group] for group in found]
    # e.js is alone after the split, and one file on its own is not bundled.
    assert names == [['a.js', 'b.js'], ['c.js', 'd.js']]


def test_a_run_becomes_one_tag_where_its_last_file_was(tmp_path, monkeypatch):
    monkeypatch.setenv('NAOTA_BUNDLE', '1')
    dashboard = write_dashboard(
        tmp_path,
        {'a.js': 'var A = 1;\n', 'b.js': '// note\nvar B = A + 1;\n', 'c.js': 'var C = 3;'},
    )
    single = current_tag(dashboard, 'c.js')
    page = html_page(
        current_tag(dashboard, 'a.js'),
        '<div id=x></div>',
        current_tag(dashboard, 'b.js'),
        '<script>inline()</script>',
        single,
    )
    output, fresh = static_bundle.apply(page, dashboard)
    head_part = output.split('<script>(function(i,L)')[0]
    assert 'a.js?v=' not in head_part  # a.js is left only inside the fallback's file list
    bundle_pos = output.index('/static/_bundle/')
    assert output.index('<div id=x></div>') < bundle_pos  # the bundle sits where b.js was
    assert bundle_pos < output.index('<script>inline()</script>')
    assert single in output  # c.js, alone after the inline script, is not touched

    bundles = [name for name, version in fresh.items() if version]
    assert len(bundles) == 1 and bundles[0].startswith('_bundle/')
    assert fresh['a.js'] is None and fresh['b.js'] is None and 'c.js' not in fresh
    body, compressed, version = static_bundle.get(bundles[0])
    assert fresh[bundles[0]] == version and gzip.decompress(compressed) == body
    assert f'/static/{bundles[0]}?v={version}' in output


def test_a_stale_fingerprint_leaves_its_run_alone(tmp_path, monkeypatch):
    monkeypatch.setenv('NAOTA_BUNDLE', '1')
    dashboard = write_dashboard(tmp_path, {'a.js': 'var A = 1;\n', 'b.js': 'var B = 2;\n'})
    page = html_page(static_script('a.js', '00000000'), current_tag(dashboard, 'b.js'))
    output, fresh = static_bundle.apply(page, dashboard)
    assert output == page and fresh == {}


def test_bundling_can_be_turned_off(tmp_path, monkeypatch):
    monkeypatch.setenv('NAOTA_BUNDLE', '0')
    dashboard = write_dashboard(tmp_path, {'a.js': 'var A=1;', 'b.js': 'var B=2;'})
    page = html_page(current_tag(dashboard, 'a.js'), current_tag(dashboard, 'b.js'))
    assert static_bundle.apply(page, dashboard) == (page, {})


def test_bundle_counter_and_line_table_point_back_to_each_file():
    files = {
        'a.js': b'var a = 1;\nvar a2 = 2;\n',
        'b.js': b'// no trailing newline\nvar b = 3;',
        'c.js': b"'use strict';\nvar c = 4;\n",
    }
    body, _version, bundle_id, line_table = static_bundle.build(list(files.items()))
    text = body.decode()
    lines = text.split('\n')
    # The counter comes first, so no file's "use strict" becomes the prologue of the bundle.
    assert lines[0].startswith('window.__naotaBundle=')
    for start, rel in line_table:
        expected = files[rel].decode().splitlines()
        assert lines[start - 1 : start - 1 + len(expected)] == expected, rel
    assert text.rstrip().endswith(f'window.__naotaBundle["{bundle_id}"]=3;')


# Node script: run the bundle (or nothing) in a fresh context, then the inline fallback, and
# report what the files logged and which script tags the fallback wrote.
FALLBACK_PROBE = """
const vm = require('vm');
function execute(source) {{
  const log = [];
  const written = [];
  const sandbox = {{
    log,
    document: {{ write(tag) {{ written.push(/src="([^"]+)"/.exec(tag)[1]); }} }},
  }};
  sandbox.window = sandbox;
  vm.createContext(sandbox);
  if (source !== null) {{
    try {{ vm.runInContext(source, sandbox); }} catch (err) {{ /* one file threw */ }}
  }}
  vm.runInContext({inline}, sandbox);
  return {{ log, written }};
}}
const bundled = {bundle};
const withoutThrow = bundled.replace("throw new Error('boom');", '');
console.log(JSON.stringify([execute(bundled), execute(null), execute(withoutThrow)]));
"""


def test_fallback_makes_the_bundle_act_like_separate_files(tmp_path):
    """Run the bundle and its inline fallback in node. A file that throws only loses itself; a
    bundle that never ran (syntax error, missing) makes the fallback load every file; a clean
    run makes it load none."""
    node = shutil.which('node')
    if node is None:
        return
    files = [
        ('a.js', b"log.push('a');\n"),
        ('b.js', b"log.push('b'); throw new Error('boom');\n"),
        ('c.js', b"log.push('c');\n"),
    ]
    body, _version, bundle_id, _lines = static_bundle.build(files)
    fallback = static_bundle._fallback(bundle_id, ['/a.js', '/b.js', '/c.js'])
    inline_code = fallback[len('<script>') : -len('</script>')]
    probe = FALLBACK_PROBE.format(inline=json.dumps(inline_code), bundle=json.dumps(body.decode()))
    finished = subprocess.run([node, '-e', probe], capture_output=True, text=True, timeout=30)
    assert finished.returncode == 0, finished.stderr
    one_threw, never_ran, all_clean = json.loads(finished.stdout)
    assert one_threw == {'log': ['a', 'b'], 'written': ['/c.js']}
    assert never_ran == {'log': [], 'written': ['/a.js', '/b.js', '/c.js']}
    assert all_clean == {'log': ['a', 'b', 'c'], 'written': []}


def test_disk_cache_outlives_a_restart_and_drops_unused_entries(tmp_path, monkeypatch):
    disk = tmp_path / 'cache'
    dashboard = write_dashboard(
        tmp_path / 'dash',
        {'x.js': '// comment\nvar x = 1;\n', 'y.css': '/* c */ a { color: red; }'},
    )
    monkeypatch.setattr(tinh_gon, '_DISK_USED', set())
    tinh_gon.set_cache_dir(disk)

    def fetch(rel):
        return tinh_gon.ban_phuc_vu(dashboard / rel, rel)

    def minify_again(*_args):
        raise AssertionError('minified again')

    try:
        script_before = fetch('x.js')
        fetch('y.css')
        assert len(list(disk.iterdir())) == 2
        (disk / 'stale.js').write_bytes(b'old')

        # A restart: memory caches are empty, and any new minify call is a failure.
        tinh_gon._NHO.clear()
        monkeypatch.setattr(tinh_gon, '_DISK_USED', set())
        monkeypatch.setattr(tinh_gon, 'nen_js', minify_again)
        monkeypatch.setattr(tinh_gon, 'nen_css', minify_again)
        assert fetch('x.js') == script_before
        fetch('y.css')
        assert tinh_gon.prune_disk_cache() == 1 and not (disk / 'stale.js').exists()
        body, compressed, version = tinh_gon.gzip_of(dashboard / 'x.js', 'x.js')
        assert (body, version) == script_before and gzip.decompress(compressed) == body
    finally:
        tinh_gon._DISK_DIR = None
        tinh_gon._NHO.clear()


def test_main_py_uses_the_bundle_the_warm_up_and_precompressed_files():
    source = (SERVER / 'main.py').read_text(encoding='utf-8')
    page_route = source.split('async def root()', 1)[1].split('\n@app.', 1)[0]
    assert 'to_thread(static_bundle.apply, html, DASHBOARD_PATH)' in page_route
    assert page_route.index('static_bundle.apply') < page_route.index('id="naota-fresh"')
    assert 'tinh_gon.set_cache_dir(' in source and 'static_bundle.warm' in source
    assert 'static_bundle.get(str(path).replace(' in source and 'tinh_gon.gzip_of' in source


def function_node(path: Path, name: str):
    """The def or async def called `name` anywhere in the module at `path`."""
    module = ast.parse(path.read_text(encoding='utf-8'))
    function_types = (ast.FunctionDef, ast.AsyncFunctionDef)
    matches = [
        node for node in ast.walk(module) if isinstance(node, function_types) and node.name == name
    ]
    if not matches:
        raise AssertionError(name)
    return matches[0]


THREADED_MAIN_ROUTES = (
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


def test_partners_page_reads_run_off_the_event_loop():
    """Reads the Partners page fires on open touch files or SQLite, so they are plain `def`:
    FastAPI then runs them on a worker thread instead of the event loop every other request,
    static files included, is queued on."""
    resonance_route = function_node(SERVER / 'resonance_api.py', 'resonance_agents')
    assert isinstance(resonance_route, ast.FunctionDef)
    for name in THREADED_MAIN_ROUTES:
        assert isinstance(function_node(SERVER / 'main.py', name), ast.FunctionDef), name
    compression = (SERVER / 'nen_phan_hoi.py').read_text(encoding='utf-8')
    assert 'await asyncio.to_thread(gzip.compress' in compression
    graph = (SERVER / 'routes' / 'graph.py').read_text(encoding='utf-8')
    assert 'await asyncio.to_thread(json.dumps' in graph


if __name__ == '__main__':
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
