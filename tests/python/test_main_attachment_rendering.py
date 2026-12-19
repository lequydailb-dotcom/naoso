"""Project and chat attachments: the shared renderer must reproduce the old main output.

The functions main used before the split are kept below as text and executed against fake
readers, so every case can be compared with what the old code printed. A few tests also run the
real main against files written to a scratch folder.
"""

from _paths import ROOT, SERVER  # noqa: F401
import ast
import importlib.util
import os
import tempfile
import unittest
import weakref
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

SCRATCH = Path(tempfile.mkdtemp(prefix='main-attachments-'))
SCRATCH_ENV = (
    ('NAOTA_STATE_DIR', 'state'),
    ('BRAINS_DIR', 'brains'),
    ('OBSIDIAN_VAULT_PATH', 'vault'),
    ('BRAIN_PATH', 'brain'),
    ('SOURCES_PATH', 'sources'),
    ('NAOTA_SESSIONS_DB', 'sessions.sqlite3'),
)
for env_name, leaf in SCRATCH_ENV:
    os.environ[env_name] = str(SCRATCH / leaf)

import main

if importlib.util.find_spec('main_attachment_rendering'):
    import main_attachment_rendering as R
else:
    R = None

# How main rendered project and chat attachments before main_attachment_rendering existed.
# The behaviour is frozen and the text below is executed with fake readers and stores; the
# code itself is written out again here in its own words.
LEGACY_SOURCE = r'''
_PROJECT_LIST_HEAD = (
    "\n\n# === TÀI LIỆU & LINK CỦA PROJECT (project documents and links) ===\n"
    "This is a LIST, not the content: open a file with a file-reading tool when needed; do not"
    " guess its content from its name. A link opens only if this turn has a web-browsing tool;"
    " without one, say so plainly instead of guessing the page.\n"
)
_PROJECT_PINNED_HEAD = (
    "\n\n# === NỘI DUNG FILE ĐÃ GHIM"
    " (pinned file content, preloaded: no need to open it again) ==="
)
_SESSION_LIST_HEAD = (
    "\n\n# === TÀI LIỆU & LINK NGƯỜI DÙNG GẮN VÀO CUỘC NÀY"
    " (documents and links the user attached to this chat) ===\n"
    'The user attached these by hand in the "In this conversation" panel, so they matter to'
    " THIS chat. Still a LIST, not the content: open a file with a file-reading tool when"
    " needed; do not guess its content from its name.\n"
)
_SESSION_PINNED_HEAD = (
    "\n\n# === NỘI DUNG FILE ĐÃ GHIM TRONG CUỘC NÀY"
    " (pinned file content of this chat, preloaded: no need to open it again) ==="
)


def _asset_sections(rows, sections, list_head, pinned_head):
    """The list under its header, then the preloaded pinned text under its own header."""
    text = ""
    if rows:
        text += list_head + "\n".join(rows)
    if sections:
        text += pinned_head + "".join(sections)
    return text


def _liet_ke_tai_lieu(brain, files, links):
    """Return (list rows, pinned sections) for a set of attached files and links.

    Pinned text files are read and preloaded within a per-file and a shared total cap. A pin
    that cannot be loaded still gets a row that says why, so the model never assumes it read
    something it did not. Project and chat attachments share this one set of rules.
    """
    rows = []
    sections = []
    budget = PROJECT_GHIM_TONG_MAX
    for entry in files[:PROJECT_FILES_LIET_KE]:
        name = entry.get("name") or ""
        path = entry.get("path") or ""
        label = f"{name} - {path}"
        if not entry.get("pinned"):
            rows.append("- [file] " + label)
            continue
        if os.path.splitext(path)[1].lower() not in PROJECT_GHIM_DUOI:
            rows.append("- [file, pinned but binary - open it yourself when needed] " + label)
            continue
        try:
            # The read path check, which accepts both path conventions inside the browse root.
            text = _safe_serve_path(brain, path).read_text(encoding="utf-8", errors="replace")
        except Exception:
            rows.append("- [file, pinned but unreadable] " + label)
            continue
        piece = text[:min(PROJECT_GHIM_FILE_MAX, max(0, budget))]
        if not piece:
            rows.append("- [file, pinned but no room left to load it this turn] " + label)
            continue
        budget -= len(piece)
        clipped = " (clipped)" if len(piece) < len(text) else ""
        sections.append(f"\n## {label}{clipped}\n{piece}")
    for link in links[:PROJECT_FILES_LIET_KE]:
        url = link.get("url")
        row = f"- [link] {link.get('label') or url} - {url}"
        if link.get("pinned"):
            row += " (pinned)"
        rows.append(row)
    return rows, sections


def _project_block(project_id, instructions_only=False):
    """Project instructions, then its attachments unless only the instructions are wanted.

    Instructions are rules of behaviour and are always kept; the attachment list is reference
    data that the token-saving path may leave out.
    """
    try:
        project = get_store().get_project_full(project_id)
    except Exception:
        return ""
    if not project:
        return ""
    block = main_prompt_rendering.render_project_instructions(
        project.get("name") or "",
        project.get("instructions") or "",
        instructions_max=sessions.PROJECT_INSTRUCTIONS_MAX,
    )
    files = project.get("files") or []
    links = project.get("links") or []
    if instructions_only or not (files or links):
        return block
    rows, sections = _liet_ke_tai_lieu(project.get("brain") or "brain", files, links)
    return block + _asset_sections(rows, sections, _PROJECT_LIST_HEAD, _PROJECT_PINNED_HEAD)


def _session_attachments(session_id):
    """(brain, files, links) of a known chat, or None when the store has no such chat."""
    store = get_store()
    chat = store.get_session(session_id)
    if not chat:
        return None
    attached_files = store.list_session_files(session_id)
    attached_links = store.list_session_links(session_id)
    return chat.get("brain") or "brain", attached_files, attached_links


def _session_block(session_id):
    """Files and links the user attached to this one chat, under the same caps as a project."""
    found = None
    if session_id:
        try:
            found = _session_attachments(session_id)
        except Exception:
            found = None
    if found is None:
        return ""
    brain, files, links = found
    if not (files or links):
        return ""
    rows, sections = _liet_ke_tai_lieu(brain, files, links)
    return _asset_sections(rows, sections, _SESSION_LIST_HEAD, _SESSION_PINNED_HEAD)
'''
# The old code listed at most this many files and links, and capped pinned text like this.
LEGACY_LIST_MAX = 15
LEGACY_FILE_MAX = 2000
LEGACY_TOTAL_MAX = 6000


def pinned_files(count, *, suffix='md', name=str):
    return [{'name': name(i), 'path': f'{i}.{suffix}', 'pinned': 1} for i in range(count)]


def fake_store(project=None, *, session=None, files=(), links=()):
    return SimpleNamespace(
        get_project_full=lambda identifier: project,
        get_session=lambda identifier: session,
        list_session_files=lambda identifier: files,
        list_session_links=lambda identifier: links,
    )


def is_pinned_text(entry):
    suffix = os.path.splitext(entry.get('path') or '')[1].lower()
    return entry.get('pinned') and suffix in main.PROJECT_GHIM_DUOI


class AttachmentRendererMatchesLegacy(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(R, 'Pure shared attachment rendering is missing')
        self.limits = dict(
            list_max=LEGACY_LIST_MAX,
            allowed_suffixes=main.PROJECT_GHIM_DUOI,
            file_max=LEGACY_FILE_MAX,
            total_max=LEGACY_TOTAL_MAX,
        )

    def exec_legacy(self, files, links, loaded, *, reader=None, store=None):
        """Run LEGACY_SOURCE; by default its file reader hands back `loaded` row by row.

        Returns the legacy namespace and the list of paths the default reader was asked for.
        """
        pending_by_path = {}
        for entry, text in zip(files[:LEGACY_LIST_MAX], loaded):
            if is_pinned_text(entry):
                pending_by_path.setdefault(entry.get('path') or '', []).append(text)
        requested_paths = []

        def scripted_reader(brain, path):
            requested_paths.append(path)
            text = pending_by_path[path].pop(0)

            def scripted_read(**kwargs):
                self.assertEqual(kwargs, {'encoding': 'utf-8', 'errors': 'replace'})
                if text is None:
                    raise OSError('synthetic unavailable')
                return text

            return SimpleNamespace(read_text=scripted_read)

        namespace = dict(
            os=os,
            PROJECT_FILES_LIET_KE=LEGACY_LIST_MAX,
            PROJECT_GHIM_FILE_MAX=LEGACY_FILE_MAX,
            PROJECT_GHIM_TONG_MAX=LEGACY_TOTAL_MAX,
            PROJECT_GHIM_DUOI=main.PROJECT_GHIM_DUOI,
            _safe_serve_path=reader or scripted_reader,
            get_store=lambda: store,
            main_prompt_rendering=main.main_prompt_rendering,
            sessions=main.sessions,
        )
        exec(LEGACY_SOURCE, namespace)
        return namespace, requested_paths

    def assert_lists_match_legacy(self, files, links, loaded):
        namespace, _ = self.exec_legacy(files, links, loaded)
        self.assertEqual(
            R.render_attachment_lists(files, links, loaded, **self.limits),
            namespace['_liet_ke_tai_lieu']('brain', files, links),
        )

    def render_protected(self, files, links, loaded, **limits):
        return R.render_attachment_lists(
            files, links, loaded, **(limits or self.limits), preserve_full_protected=True
        )

    # -- lists compared with the old code --------------------------------------------------------

    def test_nothing_attached_and_links_only_match_legacy(self):
        self.assert_lists_match_legacy([], [], [])
        links = [
            {'url': 'https://example.test', 'label': 'Reference', 'pinned': 1},
            {'url': 'https://other.test', 'label': '', 'pinned': 0},
        ]
        self.assert_lists_match_legacy([], links, [])

    def test_status_notes_for_unpinned_binary_unreadable_empty_and_upper_case_suffix(self):
        files = [
            {'name': 'Unpinned', 'path': 'a.md', 'pinned': 0},
            {'name': 'Binary', 'path': 'b.pdf', 'pinned': 1},
            {'name': 'Unavailable', 'path': 'c.txt', 'pinned': 1},
            {'name': 'Empty', 'path': 'd.md', 'pinned': 1},
            {'name': 'Text', 'path': 'e.TXT', 'pinned': 1},
        ]
        self.assert_lists_match_legacy(files, [], [None, None, None, '', 'text\r\n'])

    def test_per_file_cap_total_cap_and_list_cap_match_legacy(self):
        files = pinned_files(18)
        links = [{'url': f'https://example.test/{i}', 'pinned': i % 2} for i in range(18)]
        loaded = [str(i) * 3500 for i in range(18)]
        self.assert_lists_match_legacy(files, links, loaded)
        rows, sections = R.render_attachment_lists(files, links, loaded, **self.limits)
        self.assertEqual(len(sections), 3)
        self.assertTrue(all('no room left' in row for row in rows[:12]))
        self.assertEqual(len([row for row in rows if row.startswith('- [link]')]), 15)

    def test_rows_sharing_one_path_each_keep_what_was_read_for_them(self):
        files = [{'name': f'row-{i}', 'path': 'same.md', 'pinned': 1} for i in range(4)]
        reads = ['first observation', None, '', 'later observation']
        self.assert_lists_match_legacy(files, [], reads)
        _, sections = R.render_attachment_lists(files, [], reads, **self.limits)
        self.assertEqual(
            sections,
            ['\n## row-0 - same.md\nfirst observation', '\n## row-3 - same.md\nlater observation'],
        )

    # -- full protected mode ---------------------------------------------------------------------

    def test_protected_mode_keeps_every_pinned_byte_and_row_past_all_caps(self):
        files = pinned_files(20) + [{'name': 'Unpinned', 'path': 'last.md', 'pinned': 0}]
        links = [{'url': f'https://example.test/{i}'} for i in range(20)]
        loaded = [' \r\n' + str(i) * 7000 + '\r\n ' for i in range(20)] + [None]
        rows, sections = self.render_protected(
            files,
            links,
            loaded,
            list_max=1,
            allowed_suffixes=main.PROJECT_GHIM_DUOI,
            file_max=1,
            total_max=1,
        )
        self.assertEqual(len(sections), 20)
        for i, section in enumerate(sections):
            self.assertEqual(section, f'\n## {i} - {i}.md\n' + loaded[i])
        self.assertEqual(len(rows), 21)
        self.assertIn('- [file] Unpinned - last.md', rows)
        self.assertFalse(any('(clipped)' in section for section in sections))

    def test_protected_empty_file_shows_as_empty_not_as_out_of_budget(self):
        files = [{'name': 'Empty', 'path': 'empty.md', 'pinned': 1}]
        self.assertEqual(
            self.render_protected(files, [], ['']),
            ([], ['\n## Empty - empty.md\n']),
        )

    def test_protected_binary_and_missing_files_still_say_so(self):
        # The host relies on these notes to refuse the turn, so protection must not hide them.
        files = [
            {'name': 'Binary', 'path': 'x.pdf', 'pinned': 1},
            {'name': 'Missing', 'path': 'x.txt', 'pinned': 1},
        ]
        self.assertEqual(
            self.render_protected(files, [], [None, None]),
            R.render_attachment_lists(files, [], [None, None], **self.limits),
        )

    # -- the real main against files on disk -----------------------------------------------------

    def test_real_project_and_session_blocks_match_legacy_on_scratch_files(self):
        folder = Path(tempfile.mkdtemp(dir=SCRATCH))
        files = [{'name': f'Document {n}', 'path': f'{n}.txt', 'pinned': 1} for n in range(19)]
        for n, entry in enumerate(files):
            padded = ' \r\n' + str(n) * 3500 + '\r\n '
            (folder / entry['path']).write_bytes(padded.encode('utf-8'))
        (folder / 'bad.txt').write_bytes(b'invalid:\xff\r\n')
        files[1] = {'name': 'Invalid UTF-8', 'path': 'bad.txt', 'pinned': 1}
        files[2] = {'name': 'Unavailable', 'path': 'missing.txt', 'pinned': 1}
        links = [{'url': 'https://example.test', 'label': 'Reference', 'pinned': 1}]
        project = {
            'name': 'Owner Project',
            'instructions': ' Preserve rule.\r\n ',
            'brain': 'brain',
            'files': files,
            'links': links,
        }
        store = fake_store(project, session={'brain': 'brain'}, files=files, links=links)

        def disk_reader(brain, relative):
            return folder / relative

        legacy, _ = self.exec_legacy(files, links, [], reader=disk_reader, store=store)
        with (
            patch.object(main, 'get_store', return_value=store),
            patch.object(main, '_safe_serve_path', side_effect=disk_reader),
        ):
            self.assertEqual(main._project_block('project'), legacy['_project_block']('project'))
            self.assertEqual(main._session_block('session'), legacy['_session_block']('session'))
            self.assertEqual(
                main._project_block('project', True), legacy['_project_block']('project', True)
            )

    def test_real_main_reads_the_same_rows_in_the_same_order_after_the_budget_runs_out(self):
        files = [
            {'name': str(i), 'path': 'same.md' if i < 3 else f'{i}.md', 'pinned': 1}
            for i in range(18)
        ]
        read_log = []

        def counting_reader(brain, path):
            read_log.append(path)
            return SimpleNamespace(read_text=lambda **kwargs: str(len(read_log)) * 3500)

        legacy, _ = self.exec_legacy(files, [], [], reader=counting_reader)
        expected = legacy['_liet_ke_tai_lieu']('brain', files, [])
        legacy_reads = list(read_log)
        read_log.clear()
        with patch.object(main, '_safe_serve_path', side_effect=counting_reader):
            actual = main._liet_ke_tai_lieu('brain', files, [])
        self.assertEqual(actual, expected)
        self.assertEqual(read_log, legacy_reads)
        self.assertEqual(len(read_log), 15)

    def test_real_main_drops_each_large_source_before_reading_the_next(self):
        class TrackedText(str):
            """A str subclass, so a weak reference can tell when the text is freed."""

        files = pinned_files(15)
        alive = []
        peak_alive = []

        def read_big_text(path):
            big = TrackedText(path + 'x' * 100000)
            alive.append(weakref.ref(big))
            # How many of the big texts handed out so far are still held by someone.
            peak_alive.append(sum(ref() is not None for ref in alive))
            return big

        def large_reader(brain, path):
            return SimpleNamespace(read_text=lambda **kwargs: read_big_text(path))

        legacy, _ = self.exec_legacy(files, [], [], reader=large_reader)
        expected = legacy['_liet_ke_tai_lieu']('brain', files, [])
        self.assertLessEqual(max(peak_alive), 2)
        alive.clear()
        peak_alive.clear()
        with patch.object(main, '_safe_serve_path', side_effect=large_reader):
            actual = main._liet_ke_tai_lieu('brain', files, [])
        self.assertEqual(actual, expected)
        self.assertLessEqual(
            max(peak_alive), 2, 'Ordinary rendering retained every complete raw source'
        )

    # -- pure module contract --------------------------------------------------------------------

    def test_prepared_prefix_clips_like_full_text_and_is_refused_in_protected_mode(self):
        self.assertTrue(
            hasattr(R, 'PreparedAttachmentText'), 'Bounded ordinary attachment DTO is missing'
        )
        files = [{'name': 'Large', 'path': 'large.md', 'pinned': 1}]
        prepared = R.PreparedAttachmentText('x' * 2000, 100000)
        self.assertEqual(
            R.render_attachment_lists(files, [], [prepared], **self.limits),
            R.render_attachment_lists(files, [], ['x' * 100000], **self.limits),
        )
        with self.assertRaisesRegex(ValueError, 'full'):
            self.render_protected(files, [], [prepared])

    def test_project_and_session_headers_match_legacy_for_each_mix_of_parts(self):
        for rows, sections in (
            ([], []),
            (['line'], []),
            ([], ['\nsection']),
            (['line'], ['\nsection']),
        ):
            project = {'name': '', 'instructions': '', 'files': [1], 'links': []}
            store = fake_store(project, session={}, files=[1], links=[])
            legacy, _ = self.exec_legacy([], [], [], store=store)
            legacy['_liet_ke_tai_lieu'] = lambda *args: (rows, sections)
            store.get_session = lambda identifier: {'brain': 'brain'}
            self.assertEqual(
                R.render_project_assets(rows, sections), legacy['_project_block']('project')
            )
            self.assertEqual(
                R.render_session_assets(rows, sections), legacy['_session_block']('session')
            )

    def test_module_imports_nothing_that_could_do_io(self):
        tree = ast.parse(Path(R.__file__).read_text(encoding='utf-8'))
        top_level_imports = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                top_level_imports |= {alias.name.split('.')[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module:
                top_level_imports.add(node.module.split('.')[0])
        self.assertFalse(top_level_imports - {'__future__', 'os', 'dataclasses'})
        with patch('builtins.open', side_effect=AssertionError('unexpected I/O')):
            rows, sections = R.render_attachment_lists(
                [{'path': 'x.md', 'pinned': 1}], [], ['raw'], **self.limits
            )
            self.assertIn('raw', R.render_project_assets(rows, sections))
            self.assertIn('raw', R.render_session_assets(rows, sections))


if __name__ == '__main__':
    unittest.main()
