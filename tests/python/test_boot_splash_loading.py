"""The start-up screen, one shared "Loading..." look, and graph counts only on the graph.

    python tests/run.py boot_splash_loading      (no network; node runs the pure helpers)

The aim: a start-up screen that stays until the whole interface is ready (after an update most
slow spots fall in the first minute), the Partners page's loading effect on every screen that
waits, and the "N notes, M links" counter only on the neural graph screen."""

from _paths import ROOT, SERVER  # noqa: E402  (also puts server/ on sys.path)
import json
import re
import shutil
import subprocess

DASHBOARD = ROOT / 'dashboard'


def dashboard_file(name):
    return (DASHBOARD / name).read_text(encoding='utf-8')


def between(text, start, end):
    return text.split(start, 1)[1].split(end, 1)[0]


def css_rule(css, selector):
    return between(css, f'\n{selector} {{', '}')


def dictionary(lang):
    return json.loads((DASHBOARD / 'i18n' / f'{lang}.json').read_text(encoding='utf-8'))


def run_splash_helpers(*expressions):
    """Loads boot-splash.js in node as `b`, evaluates the expressions, returns them as a list.

    Returns None when node is not installed, so those checks are skipped on such a machine."""
    node = shutil.which('node')
    if not node:
        return None
    module = json.dumps(str(DASHBOARD / 'boot-splash.js'))
    script = f'const b=require({module});console.log(JSON.stringify([{",".join(expressions)}]))'
    finished = subprocess.run([node, '-e', script], capture_output=True, text=True, timeout=30)
    assert finished.returncode == 0, finished.stderr
    return json.loads(finished.stdout)


def test_the_splash_is_painted_first_and_leaves_after_the_first_page():
    html = dashboard_file('index.html')
    body = html.split('<body>', 1)[1]
    assert body.index('id="bootSplash"') < body.index('<div class="hud">')  # before anything else
    assert 'data-i18n="boot.starting"' in body
    assert 'id="bootSub" data-i18n="boot.just_started" hidden' in body
    assert html.index('/static/i18n/index.js') < html.index('/static/boot-splash.js')
    page_started = (
        r'khoiPhucTrang\(\);\s*\n\s*//[^\n]*\n\s*try \{\s*'
        r'if \(window\.NaotaBoot\) window\.NaotaBoot\.pageStarted\(\);\s*\}'
    )
    assert re.search(page_started, dashboard_file('console.js'))
    root_route = between(
        (SERVER / 'main.py').read_text(encoding='utf-8'), 'async def root()', '\n@app.'
    )
    assert '"up": int(time.time() - _PROCESS_STARTED)' in root_route


def test_the_splash_helpers_decide_correctly():
    shown = '{getClientRects:()=>[1],closest:()=>null}'
    hidden = '{getClientRects:()=>[],closest:()=>null}'
    in_splash = '{getClientRects:()=>[1],closest:()=>({})}'
    skipped = "{getClientRects:()=>[1],closest:(s)=>s==='[data-boot-skip]'?{}:null}"
    answers = run_splash_helpers(
        'b.justStarted({up:30})',
        'b.justStarted({up:500})',
        'b.justStarted({})',
        f'b.loaderVisible([{shown}])',
        f'b.loaderVisible([{hidden}])',
        f'b.loaderVisible([{in_splash}])',
        'b.MAX_MS<=15000',
        f'b.loaderVisible([{skipped}])',
    )
    if answers is None:
        return
    # Just restarted, up for long, no info, a visible loader, a hidden one, one inside the splash
    # itself, the cap, and a visible line never meant to go away (the end of the endless chat list).
    assert answers == [True, False, False, True, False, False, True, False]


def test_a_loader_out_of_view_does_not_keep_the_splash():
    """2026-11-12: the endless chat list ends with a "Loading more..." line that sits below the
    fold of its scrolling list whenever there are more chats than fit. It has a box, so the splash
    took it for a page still loading and stayed the whole DATA_MAX_MS on every start (measured:
    data ready after about 1 s, app shown at 4 s)."""
    setup = (
        'const box=(t,b,l,r)=>({top:t,bottom:b,left:l,right:r,width:r-l,height:b-t});'
        'const node=(rect,parent)=>({getClientRects:()=>[1],closest:()=>null,'
        'getBoundingClientRect:()=>rect,parentElement:parent||null});'
        'const env={w:1000,h:800,clips:(el)=>!!el.scrolls};'
        'const list={scrolls:true,getBoundingClientRect:()=>box(100,500,0,300),parentElement:null};'
        'const plain={scrolls:false,getBoundingClientRect:()=>box(100,500,0,300),parentElement:null};'
    )
    cases = [
        'node(box(200,240,0,300),list)',  # inside the list's window: counts
        'node(box(900,940,0,300),list)',  # below the list's fold: does not
        'node(box(40,80,0,300),list)',  # scrolled above the list: does not
        'node(box(600,640,0,300),plain)',  # the parent does not clip: counts
        'node(box(850,890,0,300),null)',  # below the screen: does not
        'node(box(200,240,1200,1400),null)',  # off to the right: does not
        'node(box(900,940,0,300),list),node(box(200,240,0,300),null)',  # one of two counts
    ]
    calls = ','.join(f'b.loaderVisible([{case}],env)' for case in cases)
    answers = run_splash_helpers(f'...(()=>{{{setup}return [{calls}]}})()')
    if answers is None:
        return
    assert answers == [True, False, False, True, False, False, True]
    # The endless chat list is what this is for: its last line carries the loader class.
    assert 'class="cside-more pg-loading"' in dashboard_file('sessions-ui.js')


def test_an_early_splash_never_reveals_bare_keys():
    """2026-11-12: now that the splash leaves as soon as the first page has its data, the
    dictionary has to be there too, or labels drawn by scripts show up as keys. The splash waits
    for it (same cap), and the background strip, whose first answer can arrive before the
    dictionary, redraws itself once the words are in."""
    answers = run_splash_helpers(
        'b.wordsReady({NaotaI18n:{ready:()=>false}})',
        'b.wordsReady({NaotaI18n:{ready:()=>true}})',
        'b.wordsReady({})',
        'b.wordsReady(null)',
        "b.wordsReady({NaotaI18n:{ready(){throw new Error('x')}}})",
    )
    if answers is None:
        return
    # Not there yet, there, no i18n module, no window, a broken module: only the first holds it.
    assert answers == [False, True, True, True, True]
    splash = dashboard_file('boot-splash.js')
    assert (
        "return loaderVisible(document.querySelectorAll('.pg-loading')) || !wordsReady(window);"
        in splash
    )
    assert 'if (busy()) calmSince = 0;' in splash
    strip = dashboard_file('background-strip.js')
    redraw_on_words = (
        "window.addEventListener('naota:i18n', () => {\n\t\tif (lastData) draw(lastData);\n\t});"
    )
    assert redraw_on_words in strip
    draw_keeps_answer = (
        r'function draw\(answer\) \{\n\s*const box = host\(\);\n\s*if \(!box\) return;\n\s*'
        r'lastData = answer;'
    )
    assert re.search(draw_keeps_answer, strip)


def test_the_splash_leaves_soon_after_the_data_and_never_waits_long_on_a_slow_list():
    """2026-11-12: on a slow machine the splash read as "Naota loads slowly". Waiting for the first
    page's data has its own, shorter cap; a healthy page hands over within a tenth of a second of
    its last loader."""
    answers = run_splash_helpers(
        'b.shouldHide(5000,0,1000)',  # no page opened yet: stay
        'b.shouldHide(1000,900,0)',  # a loader is visible: stay
        'b.shouldHide(1000,900,1000-b.QUIET_MS+1)',  # quiet, but not for long enough
        'b.shouldHide(1000,900,1000-b.QUIET_MS)',  # quiet long enough: go
        'b.shouldHide(900+b.DATA_MAX_MS-1,900,0)',  # a slow list, cap not reached
        'b.shouldHide(900+b.DATA_MAX_MS,900,0)',  # a slow list, cap reached: go
        'b.DATA_MAX_MS<=5000',
        'b.DATA_MAX_MS<b.MAX_MS',
        'b.QUIET_MS<=100',
        'b.FADE_MS',
    )
    if answers is None:
        return
    assert answers[:9] == [False, False, False, True, False, True, True, True, True]
    # The stylesheet's fade is the one the script waits out before it removes the splash.
    fade_ms = answers[9]
    rule = css_rule(dashboard_file('console.css'), '.boot-splash')
    assert 'transition: opacity .%ds ease;' % (fade_ms // 10) in rule


def test_the_endless_chat_list_line_is_marked_to_be_skipped():
    """The "Loading more..." line at the end of the chat list never leaves the screen, so the
    splash waited the full MAX_MS on every reload. It is marked to be skipped."""
    assert '<div class="cside-more pg-loading" data-boot-skip>' in dashboard_file('sessions-ui.js')
    assert "n.closest('[data-boot-skip]')" in dashboard_file('boot-splash.js')


def test_waiting_screens_share_one_loading_look():
    console = dashboard_file('console.js')
    old_double_quoted = (
        'ic("loader", { cls: "ic-xl ic-spin" })}</div><div>${esc(t("common.loading"))}'
    )
    old_single_quoted = (
        "ic('loader', { cls: 'ic-xl ic-spin' })}</div><div>${esc(t('common.loading'))}"
    )
    assert old_double_quoted not in console and old_single_quoted not in console
    assert console.count('<div class="pg-loading pg-page">') >= 9
    lazy_load = between(
        console,
        'const neededGroup = NHOM_TRANG[key];',
        'await window.NaotaNapCham.cho(neededGroup);',
    )
    # Not "<page> - in development".
    assert 'placeholder(' not in lazy_load and 'pg-loading pg-page' in lazy_load
    # A container that lives on after its data arrives holds the loading line INSIDE itself, so no
    # spinner is left behind.
    for container in ('lnChat', 'lnReview', 'lnLog'):
        assert '<div id="%s"><div class="pg-loading">' % container in console
    assert '<div id="fmList" class="fm-list"><div class="pg-loading">' in console
    inner_loaders = {
        'studio.js': '<div class="sk3-md" id="skMd"><div class="pg-loading">',
        'chatbots.js': '<div class="cb-log-body"><div class="pg-loading">',
        'chatbots-reply-policy.js': '<div class="cb-rp-body"><div class="pg-loading">',
    }
    for name, markup in inner_loaders.items():
        assert markup in dashboard_file(name), name
    css = dashboard_file('console.css')
    for selector in ('.pg-loading::before', '.pg-loading.pg-page {', '.boot-splash {'):
        assert selector in css, selector


def test_graph_counts_appear_only_on_the_graph_screen():
    assert 'body.in-console .graph-stats { display: none; }' in dashboard_file('style.css')
    assert "document.body.classList.toggle('in-console', id !== 'home');" in dashboard_file(
        'console.js'
    )


def test_graph_counts_live_inside_the_graph_not_in_the_top_bar():
    """The node and link counter moved out of the top bar and into the graph."""
    html = dashboard_file('index.html')
    assert html.count('id="graphStats"') == 1
    assert 'id="graphStats"' not in between(html, '<header class="hud-top">', '</header>')
    graph_area = between(html, '<div class="hud-center">', '<div class="note-editor"')
    assert '<span class="graph-stats" id="graphStats">' in graph_area
    css = dashboard_file('style.css')
    rule = css_rule(css, '.graph-stats')
    for declaration in ('position: absolute;', 'top: 14px; left: 14px;', 'pointer-events: none;'):
        assert declaration in rule, declaration
    # The eye button hides it together with the labels.
    assert '.hud-center.brain-overlays-hidden .graph-stats {' in css
    assert '.navbar-brain .graph-stats' not in dashboard_file('console.css')


def test_brain_picker_counts_never_wrap():
    """The counts stay on one line in each picker row, never split in two."""
    css = dashboard_file('style.css')
    rule = css_rule(css, '.bp-sub')
    assert 'white-space: nowrap;' in rule and 'text-overflow: ellipsis;' in rule
    assert 'flex-wrap: wrap' not in rule and '.bp-sub-part' not in css
    picker = dashboard_file('brain-picker.js')
    assert 'subHtml(' not in picker and 'bp-sub-part' not in picker


def test_the_new_texts_exist_in_both_languages():
    for lang in ('vi', 'en'):
        words = dictionary(lang)
        assert words.get('boot.starting') and words.get('boot.just_started'), lang


def test_brain_picker_counts_nodes_and_links_only_once_opened(tmp_path, monkeypatch):
    """The picker shows each brain's node and link counts exactly as its graph does, fetched when
    the picker opens."""
    import graph_builder

    monkeypatch.setenv('NAOTA_STATE_DIR', str(tmp_path / 'state'))
    brain = tmp_path / 'brain'
    notes = brain / 'notes'
    notes.mkdir(parents=True)
    (notes / 'A.md').write_text('[[B]] [[C]] [[missing]]', encoding='utf-8')
    (notes / 'B.md').write_text('[[A]]', encoding='utf-8')
    (brain / 'C.md').write_text('alone', encoding='utf-8')
    (brain / '.hidden').mkdir()
    (brain / '.hidden' / 'D.md').write_text('[[A]]', encoding='utf-8')
    graph_builder._COUNTS.clear()
    counted = graph_builder.graph_counts([str(brain)])
    graph_stats = graph_builder.graph_with_etag([str(brain)], include_orphans=True)[1]['stats']
    as_graph_shows = {
        'nodes': graph_stats['total_notes'],
        'links': graph_stats['total_links'],
        'capped': False,
    }
    assert counted == as_graph_shows == {'nodes': 3, 'links': 2, 'capped': False}
    assert graph_builder.graph_counts([str(brain)], max_files=2)['capped'] is True

    picker = dashboard_file('brain-picker.js')
    open_panel = between(picker, 'function openPanel() {', '\n\tfunction closePanel()')
    assert 'requestCounts(select.value);' in open_panel  # fetched when the picker opens...
    # ...and never at page load: apart from its own body, only the panel's handlers call it.
    assert picker.split('function openPanel() {', 1)[0].count('requestCounts(') == 1
    assert "'/graph/counts?'" in picker
    route = (SERVER / 'routes' / 'graph.py').read_text(encoding='utf-8')
    assert "@routes.get('/graph/counts')" in route
    assert 'await asyncio.to_thread(graph_builder.graph_counts, roots)' in route
    for lang, word in (('vi', 'node'), ('en', 'nodes')):
        words = dictionary(lang)
        for key in ('bpick.notes', 'bpick.graph', 'app.graph_stats'):
            assert word in words[key], (lang, key)


if __name__ == '__main__':
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
