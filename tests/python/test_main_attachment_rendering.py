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

# Verbatim copy of the three main functions as they were right before the split.
LEGACY_SOURCE = r'''
def _project_block(project_id: str, chi_huong_dan: bool = False) -> str:
    """Khối hướng dẫn + tài liệu của project, để ghép vào system prompt. "" nếu không có gì.

    `chi_huong_dan=True`: CHỈ lấy phần hướng dẫn, bỏ danh sách tài liệu. Dùng cho đường tiết
    kiệm (Phase 8). Vì sao tách đôi chứ không bỏ cả khối như spec đề nghị: hướng dẫn là HỢP
    ĐỒNG HÀNH XỬ ("luôn trả lời bằng tiếng Anh", "tránh màu xanh dương"), còn danh sách tài
    liệu là dữ liệu TRA CỨU. Bỏ dữ liệu tra cứu lúc siết ngân sách thì model cùng lắm phải hỏi
    lại; bỏ hợp đồng hành xử thì cùng một project, cùng một câu hỏi, lượt này tuân luật lượt
    kia không - và người dùng không có cách nào biết vì sao, chỉ thấy Naota bướng.

    GHIM FILE = NẠP NỘI DUNG. Spec ban đầu chỉ liệt kê tên và thêm chữ "(ghim)", tức là ghim
    chỉ đổi thứ tự danh sách. Nhưng người dùng ghim bảng giá vào project thì họ nghĩ Naota đã
    BIẾT bảng giá, chứ không phải biết TÊN nó. Nạp nội dung mới làm cái nút ghim thành công
    tắc thật, và trần ở trên để chính họ cầm cán cân token.
    """
    try:
        p = get_store().get_project_full(project_id)
    except Exception:
        return ""
    if not p:
        return ""
    ra = main_prompt_rendering.render_project_instructions(
        p.get("name") or "", p.get("instructions") or "", instructions_max=sessions.PROJECT_INSTRUCTIONS_MAX)
    if chi_huong_dan:
        return ra

    files = p.get("files") or []
    links = p.get("links") or []
    if not files and not links:
        return ra

    dong, da_nap = _liet_ke_tai_lieu(p.get("brain") or "brain", files, links)
    if dong:
        ra += ("\n\n# === TÀI LIỆU & LINK CỦA PROJECT (project documents and links) ===\n"
               "This is a LIST, not the content: open a file with a file-reading tool when needed; "
               "do not guess its content from its name. A link opens only if this turn has a web-browsing tool; "
               "without one, say so plainly instead of guessing the page.\n" + "\n".join(dong))
    if da_nap:
        ra += ("\n\n# === NỘI DUNG FILE ĐÃ GHIM (pinned file content, preloaded: no need to open it again) ===" + "".join(da_nap))
    return ra

def _liet_ke_tai_lieu(brain: str, files: list, links: list):
    """(dòng liệt kê, nội dung file đã ghim) cho một danh sách tài liệu + link.

    Tách khỏi `_project_block` vì khung "file & link của CUỘC TRÒ CHUYỆN" gắn tay dùng lại
    nguyên bộ luật này. Hai chỗ mà chép đôi thì trần token trôi lệch, và trần token trôi lệch
    là kiểu hỏng không ai thấy cho tới lúc hoá đơn hoặc lỗi quá hạn mức xuất hiện.
    """
    dong, da_nap, con_lai = [], [], PROJECT_GHIM_TONG_MAX
    for f in files[:PROJECT_FILES_LIET_KE]:
        ten, duong = f.get("name") or "", f.get("path") or ""
        if not f.get("pinned"):
            dong.append(f"- [file] {ten} - {duong}")
            continue
        duoi = os.path.splitext(duong)[1].lower()
        if duoi not in PROJECT_GHIM_DUOI:
            # Nói THẲNG là ghim nhưng không nạp được, kèm lý do. Im lặng bỏ qua thì người dùng
            # ghim xong tưởng Naota đã đọc, rồi ngạc nhiên vì nó trả lời như chưa thấy gì.
            dong.append(f"- [file, pinned but binary - open it yourself when needed] {ten} - {duong}")
            continue
        try:
            # `_safe_serve_path` chứ không phải `_safe_path`: đây là đường ĐỌC, và trần duyệt
            # có thể nằm CAO hơn gốc brain (vd localhost duyệt tới cả ổ đĩa). Lúc đó một đường
            # dẫn lưu theo gốc brain sẽ không resolve được từ trần, và ngược lại - hàm serve
            # thử cả hai quy ước, cả hai đều bị khoá trong trần. Nhánh THÊM file thì vẫn dùng
            # `_safe_path` (chặt hơn): ở đó người dùng chọn từ trình duyệt file nên đường dẫn
            # chắc chắn theo trần, và ghi vào kho thì phải chặt.
            noi_dung = _safe_serve_path(brain, duong).read_text(
                encoding="utf-8", errors="replace")
        except Exception:
            dong.append(f"- [file, pinned but unreadable] {ten} - {duong}")
            continue
        cat = noi_dung[:min(PROJECT_GHIM_FILE_MAX, max(0, con_lai))]
        if not cat:
            dong.append(f"- [file, pinned but no room left to load it this turn] {ten} - {duong}")
            continue
        con_lai -= len(cat)
        thieu = " (clipped)" if len(cat) < len(noi_dung) else ""
        da_nap.append(f"\n## {ten} - {duong}{thieu}\n{cat}")
    for l in links[:PROJECT_FILES_LIET_KE]:
        dong.append(f"- [link] {l.get('label') or l.get('url')} - {l.get('url')}"
                    + (" (pinned)" if l.get("pinned") else ""))
    return dong, da_nap

def _session_block(session_id: str) -> str:
    """Tài liệu & link người dùng TỰ GẮN vào CUỘC TRÒ CHUYỆN này. "" nếu chưa gắn gì.

    Song sinh với `_project_block`, và cố ý cùng trần token: project là "luôn dùng cho mọi
    cuộc trong nhóm", còn cái này là "chỉ cuộc này". Không có nó thì nút thêm file chỉ là một
    danh sách để ngắm - người dùng gắn bảng giá vào cuộc rồi hỏi ngay, và Naota trả lời như
    chưa hề thấy gì.

    Ghim thì NẠP NỘI DUNG, y như project: gắn tên vào cho biết chỗ mà tìm, ghim vào là bảo
    Naota đọc sẵn.
    """
    if not session_id:
        return ""
    try:
        store = get_store()
        sess = store.get_session(session_id)
        if not sess:
            return ""
        files = store.list_session_files(session_id)
        links = store.list_session_links(session_id)
    except Exception:
        return ""
    if not files and not links:
        return ""
    dong, da_nap = _liet_ke_tai_lieu(sess.get("brain") or "brain", files, links)
    ra = ""
    if dong:
        ra += ("\n\n# === TÀI LIỆU & LINK NGƯỜI DÙNG GẮN VÀO CUỘC NÀY (documents and links the user attached to this chat) ===\n"
               "The user attached these by hand in the \"In this conversation\" panel, so they "
               "matter to THIS chat. Still a LIST, not the content: "
               "open a file with a file-reading tool when needed; do not guess its content from its name.\n"
               + "\n".join(dong))
    if da_nap:
        ra += ("\n\n# === NỘI DUNG FILE ĐÃ GHIM TRONG CUỘC NÀY (pinned file content of this chat, preloaded: no need to open it again) ==="
               + "".join(da_nap))
    return ra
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


class AttachmentRenderingTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(R, 'Pure shared attachment rendering is missing')
        self.limits = dict(
            list_max=LEGACY_LIST_MAX,
            allowed_suffixes=main.PROJECT_GHIM_DUOI,
            file_max=LEGACY_FILE_MAX,
            total_max=LEGACY_TOTAL_MAX,
        )

    def legacy(self, files, links, loaded, *, reader=None, store=None):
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

            def read_text(**kwargs):
                self.assertEqual(kwargs, {'encoding': 'utf-8', 'errors': 'replace'})
                if text is None:
                    raise OSError('synthetic unavailable')
                return text

            return SimpleNamespace(read_text=read_text)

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
        namespace, _ = self.legacy(files, links, loaded)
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
        files = []
        for i in range(19):
            relative = f'{i}.txt'
            (folder / relative).write_bytes((' \r\n' + str(i) * 3500 + '\r\n ').encode('utf-8'))
            files.append({'name': f'Document {i}', 'path': relative, 'pinned': 1})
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

        legacy, _ = self.legacy(files, links, [], reader=disk_reader, store=store)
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

        legacy, _ = self.legacy(files, [], [], reader=counting_reader)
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
            pass

        files = pinned_files(15)
        alive, peak_alive = [], []

        def large_reader(brain, path):
            def read_text(**kwargs):
                text = TrackedText(path + 'x' * 100000)
                alive.append(weakref.ref(text))
                peak_alive.append(sum(ref() is not None for ref in alive))
                return text

            return SimpleNamespace(read_text=read_text)

        legacy, _ = self.legacy(files, [], [], reader=large_reader)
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
            legacy, _ = self.legacy([], [], [], store=store)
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
