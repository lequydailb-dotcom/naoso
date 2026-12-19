"""Check Naota's health from outside the server: read-only, and no model is called.

It works even while the server is down, which makes it the first thing to run when Naota
seems to have stopped doing its jobs.

    python tools/sentinel.py                         # report for people
    python tools/sentinel.py --json                  # the same report as one JSON document
    python tools/sentinel.py --hours 48 --state-dir DIR --brains-dir DIR
    python tools/sentinel.py --out ~/naota-health    # also save report.json and report.md

--out refuses any folder inside the state dir, so the scan never writes where Naota keeps
its data. The exit code is always 0: read the report, not the exit code."""

import argparse
import json
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / 'server'))

import sentinel  # noqa: E402


def _brain_folders(base: Path) -> list[Path]:
    """Sub-folders of `base` that hold a Naota folder, in name order."""
    entries = sorted(base.iterdir()) if base.is_dir() else ()
    return [entry for entry in entries if entry.is_dir() and (entry / 'Naota').is_dir()]


def _options(argv) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='Read-only Naota health scan')
    parser.add_argument('--state-dir', default=os.getenv('NAOTA_STATE_DIR', str(REPO / 'server')))
    parser.add_argument('--brains-dir', default=os.getenv('BRAINS_DIR', str(REPO / 'brains')))
    parser.add_argument('--hours', type=float, default=24.0)
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--out', default='')
    return parser.parse_args(argv)


def _as_json(report) -> str:
    return json.dumps(report, ensure_ascii=False, indent=1)


def _save(report, folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'report.json').write_text(_as_json(report), encoding='utf-8')
    (folder / 'report.md').write_text(sentinel.to_markdown(report), encoding='utf-8')


def main(argv: list[str] | None = None) -> int:
    opts = _options(argv)
    state_dir = Path(opts.state_dir).expanduser().resolve()
    brains = _brain_folders(Path(opts.brains_dir).expanduser())
    report = sentinel.scan(state_dir, brains, window_s=opts.hours * 3600)
    target = Path(opts.out).expanduser().resolve() if opts.out else None
    if target is not None and (target == state_dir or state_dir in target.parents):
        print('--out must be outside the state dir', file=sys.stderr)
    else:
        if target is not None:
            _save(report, target)
        print(_as_json(report) if opts.json else sentinel.to_markdown(report))
    return 0


if __name__ == '__main__':
    sys.exit(main())
