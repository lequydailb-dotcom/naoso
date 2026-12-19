"""Reading a skill through the hub or the lazy source pins one stable file, without an edit right.

Both readers share skill_router.read_skill_asset. The cases below swap, link, grow or disable
the file in the middle of a read, and the reader has to refuse instead of returning bytes it
can no longer vouch for.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import hashlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

# These modules read the environment when imported, so aim it at a scratch folder first.
_IMPORT_STATE = tempfile.TemporaryDirectory(prefix='skill-read-import-')
_scratch = Path(_IMPORT_STATE.name)
os.environ.update(
    NAOTA_STATE_DIR=str(_scratch),
    BRAIN_PATH=str(_scratch / 'brain'),
    BRAINS_DIR=str(_scratch / 'brains'),
)

import skill_router  # noqa: E402
import skill_usage  # noqa: E402
import mcp_hub  # noqa: E402
from capability_registry import CapabilityRegistry  # noqa: E402
from lazy_skill_runtime import LazySkillSource  # noqa: E402

SLUG = 'reconcile'
BODY = b'COUNT_ALL_ROWS'
HEAD = b'---\r\nname: reconcile\r\ndescription: Reconcile authorized amount rows.\r\n'
SIZE_CAP = 1 << 20
OUTSIDE_MARK = b'PRIVATE_OUTSIDE_MARKER'
MIRROR = '.claude/skills'
ON_WINDOWS = os.name == 'nt'


def junction(link, target):
    """Make a real NTFS directory junction and hand back the completed cmd run."""
    cmd = ['cmd', '/c', 'mklink', '/J', str(link), str(target)]
    return subprocess.run(cmd, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)


def sha(data):
    return hashlib.sha256(data).hexdigest()


class _AfterRead:
    """Proxy for a binary handle that fires a callback once its bytes have been read."""

    def __init__(self, inner, hook):
        self._inner, self._hook = inner, hook

    def __enter__(self):
        return self

    def __exit__(self, *info):
        return self._inner.__exit__(*info)

    def fileno(self):
        return self._inner.fileno()

    def read(self, *size):
        chunk = self._inner.read(*size)
        self._hook()
        return chunk


def mutate_after_read(hook):
    """Patch os.fdopen so `hook` runs between reading the bytes and the closing stat."""
    original = os.fdopen

    def fdopen(fd, *args, **kwargs):
        opened = original(fd, *args, **kwargs)
        wanted = args[0] if args else kwargs.get('mode', 'r')
        return _AfterRead(opened, hook) if wanted == 'rb' else opened

    return patch.object(os, 'fdopen', fdopen)


def outside_folder(case, prefix, marker):
    """A temp folder outside the brain holding a SKILL.md with `marker`; removed on cleanup."""
    holder = tempfile.TemporaryDirectory(prefix=prefix)
    case.addCleanup(holder.cleanup)
    where = Path(holder.name)
    (where / 'SKILL.md').write_bytes(marker)
    return where


class SkillAssetReadTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='skill-asset-read-')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.slug = SLUG

    # -- helpers --

    def write(self, base='skills', body=BODY, extra=b''):
        """Put a SKILL.md with CRLF frontmatter under `base` and return its path."""
        target = self.root / base / self.slug / 'SKILL.md'
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b''.join((HEAD, extra, b'---\r\n', body)))
        return target

    def read_asset(self, slug=None):
        return skill_router.read_skill_asset(self.root, slug or self.slug)

    def lazy(self):
        reg = CapabilityRegistry(self.root / 'state')
        self.addCleanup(reg.close)
        return LazySkillSource(reg)

    def hub_call(self):
        routes = mcp_hub._builtin_tools('auto', str(self.root))[1]
        return routes['naota_use_skill']['call']

    def use_skill(self, call):
        return asyncio.run(call({'name': self.slug}))

    def disable_skill(self):
        self.write('skills/.disabled', b'OWNER_DISABLED')

    def junction_skill_dir(self, target):
        """Replace skills/<slug> with a junction aimed at `target`."""
        (self.root / 'skills').mkdir()
        link = self.root / 'skills' / self.slug
        run = junction(link, target)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.addCleanup(link.rmdir)

    # -- which copy wins, and what the receipt records --

    def test_layers_rank_in_order_and_receipt_keeps_raw_crlf_bytes(self):
        # Every later folder outranks the ones before it, so each write becomes what is read.
        for base, body in (('.agents', b'LEGACY'), (MIRROR, b'MIRROR'), ('skills', b'CANONICAL')):
            path = self.write(base, body)
            raw = path.read_bytes()
            got = self.read_asset()
            self.assertEqual(got.content, raw)
            self.assertEqual(got.content_hash, sha(raw))
            self.assertEqual(got.relative_path, path.relative_to(self.root).as_posix())
            self.assertEqual(got.frontmatter_hash, skill_router.read_frontmatter_only(path)[1])
            self.assertNotIn('\r', got.text)
            # A receipt is a snapshot: editing the file afterwards does not reach it.
            path.write_bytes(b'OWNER_EDIT_AFTER_RETURN')
            self.assertEqual(got.content, raw)

    def test_folder_with_extra_files_gets_its_base_directory_line(self):
        # A lone SKILL.md comes back untouched. When the folder also holds scripts/ or rules/,
        # the hub prepends the folder path (as Claude Code's loader does) so relative script
        # paths still resolve.
        path = self.write()
        call = self.hub_call()
        plain = self.use_skill(call)
        self.assertTrue(plain.startswith('---'), plain[:80])
        tools_dir = path.parent / 'scripts'
        tools_dir.mkdir()
        (tools_dir / 'setup.sh').write_text('echo 1\n')
        framed = self.use_skill(call)
        prefix = f'Base directory for this skill: {path.parent.resolve()}\n\n'
        self.assertTrue(framed.startswith(prefix), framed[:200])
        self.assertTrue(framed.endswith('COUNT_ALL_ROWS'))

    def test_learn_locked_skill_reads_without_edit_right(self):
        self.write(extra=b'learn_lock: true\r\nmanaged_by: system\r\n')
        self.assertIn('COUNT_ALL_ROWS', self.read_asset().text)

    # -- the file changes while it is open --

    def test_disabling_mid_read_returns_nothing_not_the_stale_mirror(self):
        self.write()
        self.write(MIRROR, b'STALE_MIRROR')
        with mutate_after_read(self.disable_skill):
            self.assertIsNone(self.read_asset())

    def test_rewrite_of_equal_length_mid_read_is_refused(self):
        path = self.write(body=b'ORIGINAL_BODY')
        before = path.stat()
        swapped = path.read_bytes().replace(b'ORIGINAL_BODY', b'MODIFIED_BODY')

        def same_size_edit():
            path.write_bytes(swapped)
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 10_000_000))

        with mutate_after_read(same_size_edit):
            self.assertIsNone(self.read_asset())

    def test_size_cap_is_inclusive_and_an_oversized_file_never_promotes_the_mirror(self):
        path = self.write()
        start = path.read_bytes()
        path.write_bytes(start + b'x' * (SIZE_CAP - len(start)))
        self.assertEqual(len(self.read_asset().content), SIZE_CAP)
        # One byte past the cap: the canonical copy is refused and the mirror may not fill in.
        with path.open('ab') as fh:
            fh.write(b'x')
        self.write(MIRROR, b'STALE_MIRROR')
        self.assertIsNone(self.read_asset())
        self.assertIsNone(self.read_asset('../reconcile'))

    # -- links pointing in or out of the brain --

    def test_symlinked_skill_must_resolve_inside_the_brain(self):
        path = self.write()
        inner = self.root / 'shared.md'
        inner.write_bytes(path.read_bytes())
        outer = self.root.parent / f'{self.root.name}-outside.md'
        self.addCleanup(outer.unlink, missing_ok=True)
        outer.write_bytes(OUTSIDE_MARK)
        path.unlink()
        try:
            path.symlink_to(inner)
        except OSError as exc:
            self.skipTest(f'OS cannot create this symlink fixture: {exc}')
        self.assertIn('COUNT_ALL_ROWS', self.read_asset().text)
        path.unlink()
        path.symlink_to(outer)
        self.assertIsNone(self.read_asset())

    def test_warm_lazy_source_falls_back_when_frontmatter_moves_after_ranking(self):
        path = self.write()
        lazy = self.lazy()
        self.assertEqual(lazy.resolve(self.root, self.slug).action, 'load')
        # skill_finder scores the skill, then its description is edited before the body is read.
        import lazy_skill_runtime

        finder = lazy_skill_runtime.skill_finder
        scored = finder.suggest

        def rank_then_edit(*args, **kwargs):
            ranking = scored(*args, **kwargs)
            text = path.read_bytes()
            path.write_bytes(
                text.replace(
                    b'Reconcile authorized amount rows.', b'Create a document from a brief.'
                )
            )
            return ranking

        with patch.object(finder, 'suggest', rank_then_edit):
            outcome = lazy.resolve(self.root, self.slug)
        self.assertEqual(
            (outcome.action, outcome.reason, outcome.context_item),
            ('fallback', 'source_manifest_changed', None),
        )

    @unittest.skipUnless(ON_WINDOWS, 'Windows directory junction fixture')
    def test_junction_to_an_outside_folder_is_not_read(self):
        self.junction_skill_dir(outside_folder(self, 'skill-outside-junction-', OUTSIDE_MARK))
        self.assertIsNone(self.read_asset())

    @unittest.skipUnless(ON_WINDOWS, 'Windows directory junction fixture')
    def test_junction_to_a_folder_inside_the_brain_still_reads(self):
        inside = self.root / 'shared'
        inside.mkdir()
        (inside / 'SKILL.md').write_bytes(b'AUTHORIZED_INSIDE_LINK')
        self.junction_skill_dir(inside)
        got = self.read_asset()
        self.assertEqual(
            (got.content, got.relative_path), (b'AUTHORIZED_INSIDE_LINK', 'shared/SKILL.md')
        )

    @unittest.skipUnless(ON_WINDOWS, 'Windows handle verification')
    def test_descriptor_failing_verification_is_closed_before_any_buffered_read(self):
        import skill_asset_io

        self.write()
        fds = []

        def query_breaks(fd):
            fds.append(fd)
            raise OSError('Synthetic handle path query unavailable')

        blocked = AssertionError('Unverified descriptor cannot read')
        with patch.object(skill_asset_io, '_windows_descriptor_path', query_breaks):
            with patch.object(os, 'fdopen', side_effect=blocked):
                self.assertIsNone(self.read_asset())
        self.assertEqual(len(fds), 1)
        # By now the descriptor has to be closed already.
        self.assertRaises(OSError, os.fstat, fds[0])

    @unittest.skipUnless(os.name == 'posix', 'POSIX nonblocking FIFO fixture')
    def test_fifo_swapped_in_is_refused_without_blocking(self):
        # A child process with a timeout, so a blocking open can never hang the run.
        child = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), '--fifo-probe'],
            capture_output=True,
            text=True,
            timeout=8,
        )
        self.assertEqual(child.returncode, 0, child.stderr)
        self.assertIn('FIFO_REFUSED_BEFORE_READ', child.stdout)

    def test_parent_relinked_for_a_moment_cannot_yield_an_outside_descriptor(self):
        path = self.write()
        elsewhere = outside_folder(
            self, 'transient-skill-outside-', b'PRIVATE_TRANSIENT_OUTSIDE_MARKER'
        )
        parked = self.root / 'held'
        folder = path.parent
        orig_resolve, orig_stat = Path.resolve, Path.stat
        state = {'active': False, 'swapped': False, 'stats': 0}

        def restore_folder():
            if not state['active']:
                return
            os.rmdir(folder) if ON_WINDOWS else folder.unlink()
            parked.rename(folder)
            state['active'] = False

        self.addCleanup(restore_folder)

        def link_away():
            folder.rename(parked)
            if not ON_WINDOWS:
                folder.symlink_to(elsewhere, target_is_directory=True)
                return
            if junction(folder, elsewhere).returncode:
                parked.rename(folder)
                self.fail('Could not create real transient junction fixture')

        def resolve_hook(candidate, *args, **kwargs):
            # As soon as the path resolves, the real folder is parked and a link to the outside
            # folder takes over its name.
            out = orig_resolve(candidate, *args, **kwargs)
            if candidate == path and not state['swapped']:
                link_away()
                state.update(active=True, swapped=True)
            return out

        def stat_hook(candidate, *args, **kwargs):
            # The second stat puts the folder back, so the path on its own looks clean again.
            out = orig_stat(candidate, *args, **kwargs)
            if candidate == path and state['active']:
                state['stats'] += 1
                if state['stats'] == 2:
                    restore_folder()
            return out

        with patch.object(Path, 'resolve', resolve_hook), patch.object(Path, 'stat', stat_hook):
            got = self.read_asset()
        self.assertTrue(state['swapped'], 'The actual parent must change after initial resolve')
        self.assertIsNone(
            got, 'An opened external descriptor cannot become an inside skill receipt'
        )

    # -- the hub and the lazy source side by side --

    def test_hub_skips_the_use_count_when_disabled_mid_load(self):
        self.write()
        call = self.hub_call()
        with mutate_after_read(self.disable_skill):
            answer = self.use_skill(call)
        self.assertTrue((self.root / 'skills/.disabled/reconcile/SKILL.md').is_file())
        self.assertTrue(answer.startswith('ERROR'), answer)
        self.assertNotIn('COUNT_ALL_ROWS', answer)
        self.assertEqual(skill_usage.read_usage(self.root), {})

    def test_hub_and_lazy_source_use_one_reader_and_the_same_receipt(self):
        line = 'Đối soát mọi dòng.'
        path = self.write(body=line.encode())
        lazy = self.lazy()
        call = self.hub_call()
        with patch.object(
            skill_router, 'read_skill_asset', wraps=skill_router.read_skill_asset
        ) as spy:
            lazy_out = lazy.resolve(self.root, self.slug)
            hub_out = self.use_skill(call)
        self.assertEqual(spy.call_count, 2)
        item = lazy_out.context_item
        self.assertIn(line, hub_out)
        self.assertIn(line, item.content)
        self.assertEqual(
            item.source_ref, f'file:skills/reconcile/SKILL.md:{sha(path.read_bytes())}'
        )
        self.assertEqual(item.metadata['policy_version'], 'lazy-skill-source-v2')
        self.assertEqual(skill_usage.read_usage(self.root)[self.slug]['use_count'], 1)


def fifo_probe():
    """Runs in a child: a FIFO dropped in after resolve must be refused before any read."""
    with tempfile.TemporaryDirectory(prefix='skill-fifo-probe-') as tmp:
        root = Path(tmp).resolve()
        target = root / 'skills/reconcile/SKILL.md'
        target.parent.mkdir(parents=True)
        target.write_bytes(b'AUTHORIZED_BEFORE_FIFO_SWAP')
        orig_stat, orig_resolve = Path.stat, Path.resolve
        seen = {'resolved': False, 'swapped': False}

        def resolve_hook(p, *args, **kwargs):
            out = orig_resolve(p, *args, **kwargs)
            seen['resolved'] = seen['resolved'] or p == target
            return out

        def stat_hook(p, *args, **kwargs):
            out = orig_stat(p, *args, **kwargs)
            if p == target and seen['resolved'] and not seen['swapped']:
                target.unlink()
                os.mkfifo(target)
                seen['swapped'] = True
            return out

        blocked = AssertionError('FIFO cannot reach a buffered read')
        with patch.object(Path, 'resolve', resolve_hook), patch.object(Path, 'stat', stat_hook):
            with patch.object(os, 'fdopen', side_effect=blocked):
                got = skill_router.read_skill_asset(root, 'reconcile')
        assert seen['swapped'] and got is None
        print('FIFO_REFUSED_BEFORE_READ')


if __name__ == '__main__':
    if sys.argv[1:] == ['--fifo-probe']:
        fifo_probe()
    else:
        unittest.main()
