"""pytest hook file: lets `pytest tests/python/<file>` import the modules under server/.

CI does not use pytest. It runs each file as a plain script (`python tests/python/test_x.py`)
because most files call `sys.exit()` at module level, which would abort pytest's collection step
as soon as the first one is imported. Moving file by file to real pytest style is background work.

Until then this file is enough for the files that ARE pytest-style: importing `_paths` puts
server/ on sys.path and redirects the process temp folder to a private directory that is removed
on exit.
"""

import os

import _paths


def pytest_configure(config):
    # Keep tmp_path inside the private temp folder, and shorter than pytest's default
    # `pytest-of-<user>/pytest-N/`: on Windows without long paths, going past 260 characters
    # makes file writes fail.
    if config.option.basetemp:
        return
    config.option.basetemp = os.path.join(_paths.TEST_TMP, 'p')
