"""Only for running a pytest-style file by hand (`pytest tests/python/<file>`).

CI never calls pytest: it starts every test file as its own script, since many of them end in a
module-level `sys.exit()` that would kill pytest while it is still collecting. Until those files
are moved to pytest style, this hook gives the pytest-style ones what the scripts get for free:
the `_paths` import puts server/ on sys.path and points the temp folder at a private directory
that is cleaned up when the process ends.
"""

import os

from _paths import TEST_TMP


def pytest_configure(config):
    # An explicit --basetemp from the command line wins. Otherwise put tmp_path under the
    # private folder with a one-letter name: pytest's own `pytest-of-<user>/pytest-N/` layout
    # can push Windows paths past 260 characters, and then file writes fail.
    if config.option.basetemp:
        return
    config.option.basetemp = os.path.join(TEST_TMP, 'p')
