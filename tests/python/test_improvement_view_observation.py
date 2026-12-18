"""The real view and source service, with a harmless dummy CLI whose bytes are observed.

No native query runs: the dummy executable is only read and hashed, never started.
"""

from _paths import ROOT, SERVER  # noqa: F401

import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import improvement_trial_selection as selection
import test_improvement_view_sources as sources


class ViewSightingTests(sources.SourceFixture, unittest.IsolatedAsyncioTestCase):
    def _frozen_service(self):
        service = self.views_service()
        self.freeze(service)
        return service

    def _observe_dummy_cli(self):
        """Make every engine selection also read a dummy CLI file; return that file's path."""
        # Put the dummy in its own temp folder. Creating it beside the pinned skill sources would
        # bump the folder ctime on Linux and look like the skill authority had changed.
        folder = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='view-runtime-')))
        dummy_cli = folder / 'inert-runtime.exe'
        dummy_cli.write_bytes(b'Synthetic binary observer; never execute')
        real_selected_engine = self.host.selected_engine

        def selected_engine_with_read():
            # Pins and frozen bindings stay as the fixture made them. The extra read only adds
            # observation I/O; it does not make anything natively ready.
            selection._read_binary(dummy_cli, selection.MAX_BINARY_BYTES)
            return real_selected_engine()

        self.enterContext(
            patch.object(self.host, 'selected_engine', side_effect=selected_engine_with_read)
        )
        return dummy_cli

    def _load_baseline(self, service):
        return service.load_current(self.owner, self.comparison['id'], 'baseline')

    async def test_real_current_view_bounds_all_twelve_nested_binary_observations(self):
        service = self._frozen_service()
        dummy_cli = self._observe_dummy_cli()
        with patch.object(selection, '_read_stable', wraps=selection._read_stable) as stable_read:
            resolved = self._load_baseline(service)
        digest_reads_of_cli = [
            call
            for call in stable_read.call_args_list
            if call.args[0] == dummy_cli and call.kwargs.get('digest')
        ]
        self.assertEqual(len(digest_reads_of_cli), 2)
        self.assertEqual(self.host.selected_engine.call_count, 12)
        self.assertEqual(hashlib.sha256(resolved.content).hexdigest(), self.proposal['base_hash'])

    async def test_binary_change_after_last_capture_cannot_escape_as_a_resolved_view(self):
        service = self._frozen_service()
        dummy_cli = self._observe_dummy_cli()
        import improvement_views as views

        real_capture = views.capture_sources
        capture_count = 0

        def capture_then_edit_cli_on_second_pass(*args, **kwargs):
            nonlocal capture_count
            result = real_capture(*args, **kwargs)
            capture_count += 1
            if capture_count == 2:
                dummy_cli.write_bytes(b'Changed after all ordinary source capture checks')
            return result

        with (
            patch.object(
                views, 'capture_sources', side_effect=capture_then_edit_cli_on_second_pass
            ),
            self.assertRaisesRegex(ValueError, 'source_changed'),
        ):
            self._load_baseline(service)
        self.assertEqual(capture_count, 2)


if __name__ == '__main__':
    unittest.main()
