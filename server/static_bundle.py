"""Serve the dashboard's start-up scripts as one bundle, assembled when the page is sent.

Why: index.html pulls in roughly 110 classic scripts before anything is drawn. Size is not the
problem (about 1.3 MB measured on the Partners page), the request count is. Over plain HTTP/1.1
(Naota at http://<vps-ip>:7777) a browser opens six connections per host, so the files queue in
about 19 rounds, and each one also passes the whole Python middleware stack. At 150 ms from the VPS
the page listed after 4.7 s; bundled it took 1.7 s (at 60 ms: 2.1 s down to 0.95 s), without errors.

How: `apply(html, dashboard_dir)` receives the page right before root() sends it (each `?v=`
already the file's crc). Every run of back-to-back plain `<script src="/static/x.js?v=crc"></script>`
tags becomes ONE tag for /static/_bundle/<id>.js, placed where the run's last tag was. The files on
disk stay separate, so editing them and tests that read index.html are unaffected.

Guarantees that keep the old behaviour:
- A run ends at any script that executes where it stands (inline code, extra attributes such as
  `id` or `type="module"`). JSON data blocks and `defer` scripts do not end it, they do not run in place.
- File order is kept; a script that moves later only finds more of the page already built.
- Separate files used to isolate errors for free. The bundle now counts each file it completes
  (`window.__naotaBundle[id] = n`), and a small inline script after it loads, in order, every file
  the bundle did not complete: those after a file that threw, or all of them after a syntax error,
  a missing bundle or a network failure. A broken file still costs only itself.
- That counter is the bundle's first statement, so no file's leading "use strict" can make the
  whole bundle strict.
- The minifier keeps each file's line count, and the bundle opens with a table of where each file
  starts (`window.__naotaBundleMap`); loi-may-khach.js maps errors back to the original file and line.
- freshness.js compares what the browser runs with the server: in `naota-fresh` the bundled files
  give way to the bundle itself (`_bundle/<id>.js`), fetched from cache under the page's own URL.

NAOTA_BUNDLE=0 turns this off and the page loads every file on its own, exactly as before.
"""

from __future__ import annotations

import gzip
import json
import os
import re
import threading
import zlib
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import tinh_gon

PREFIX = '_bundle/'
# Bundles held in memory. An update builds a new one, and an old tab may still ask for its own once.
MAX_KEPT = 8

_SCRIPT_OR_COMMENT = re.compile(r'<!--[\s\S]*?-->|<script\b([^>]*)>([\s\S]*?)</script>', re.I)
_BUNDLEABLE_ATTRS = re.compile(r'\s*src="/static/([\w./-]+\.js)\?v=([\w.]+)"\s*', re.I)
_TYPE_ATTR = re.compile(r'\btype\s*=\s*"([^"]*)"', re.I)
_SCRIPT_TYPES = ('', 'text/javascript', 'application/javascript', 'module')
_OFF_VALUES = ('0', 'false', 'no', 'off')

# bundle file name -> (raw bytes, gzipped bytes, crc)
_bundles: Dict[str, Tuple[bytes, bytes, str]] = {}
_lock = threading.Lock()


def enabled() -> bool:
    setting = os.environ.get('NAOTA_BUNDLE', '1')
    return setting.strip().lower() not in _OFF_VALUES


def _crc_hex(data: bytes) -> str:
    return format(zlib.crc32(data) & 0xFFFFFFFF, '08x')


def _holds_data(attrs: str) -> bool:
    """A `type` that is not JavaScript (JSON, templates...): the browser never runs it."""
    declared = _TYPE_ATTR.search(attrs or '')
    if declared is None:
        return False
    return declared.group(1).strip().lower() not in _SCRIPT_TYPES


def _executes_here(attrs: str, body: str) -> bool:
    """True when this <script> runs at its own position, so bundled files must not cross it."""
    if _holds_data(attrs):
        return False
    lowered = (attrs or '').lower()
    deferred_file = (
        re.search(r'\bsrc\s*=', lowered) is not None
        and re.search(r'\b(defer|async)\b', lowered) is not None
        and not body.strip()
    )
    return not deferred_file


def find_runs(html: str) -> List[List[Tuple[int, int, str, str]]]:
    """Runs of two or more bundleable tags in page order, each tag as (start, end, rel, crc)."""
    runs: List[List[Tuple[int, int, str, str]]] = []
    current: List[Tuple[int, int, str, str]] = []

    def close_run():
        if len(current) >= 2:
            runs.append(list(current))
        current.clear()

    for tag in _SCRIPT_OR_COMMENT.finditer(html):
        if tag.group(0).startswith('<!--'):
            continue
        attrs = tag.group(1) or ''
        body = tag.group(2) or ''
        plain = _BUNDLEABLE_ATTRS.fullmatch(attrs)
        if plain is not None and not body.strip():
            current.append((tag.start(), tag.end(), plain.group(1), plain.group(2)))
        elif _executes_here(attrs, body):
            close_run()
    close_run()
    return runs


def _line_count(data: bytes) -> int:
    newlines = data.count(b'\n')
    return newlines if data.endswith(b'\n') else newlines + 1


def _bundle_id(files: List[Tuple[str, bytes]]) -> str:
    joined = b'\0'.join(rel.encode() + b'\1' + data for rel, data in files)
    return _crc_hex(joined)


def build(files: List[Tuple[str, bytes]]) -> Tuple[bytes, str, str, List[list]]:
    """Assemble the bundle for [(rel, served bytes)] into (bytes, crc, id, [[first line, rel], ...]).

    `id` depends only on the files; it keys the completion counter and the line table.
    """
    ident = _bundle_id(files)
    # Line 1 holds the counter and the line table. Each file starts on a fresh line and is followed
    # by one counter line, so line k of a file is bundle line (its start + k - 1).
    line_table: List[list] = []
    chunks: List[bytes] = []
    next_line = 2
    for done, (rel, data) in enumerate(files, start=1):
        line_table.append([next_line, rel])
        chunks.append(data if data.endswith(b'\n') else data + b'\n')
        chunks.append(f';window.__naotaBundle["{ident}"]={done};\n'.encode())
        next_line += _line_count(data) + 1
    table_json = json.dumps(line_table, ensure_ascii=False, separators=(',', ':'))
    preamble = (
        f'window.__naotaBundle=window.__naotaBundle||{{}};window.__naotaBundle["{ident}"]=0;'
        f'window.__naotaBundleMap=window.__naotaBundleMap||{{}};'
        f'window.__naotaBundleMap["{ident}"]={table_json};\n'
    )
    bundle = preamble.encode() + b''.join(chunks)
    return bundle, _crc_hex(bundle), ident, line_table


def _fallback(ident: str, urls: List[str]) -> str:
    """Inline script placed after the bundle tag: loads, in order, each file the bundle left unfinished."""
    loader = (
        '(function(i,L){var d=(window.__naotaBundle||{})[i];if(d===L.length)return;'
        'for(var k=(typeof d==="number"?d+1:0);k<L.length;k++)'
        "document.write('<script src=\"'+L[k]+'\"><\\/script>');})"
    )
    return f'<script>{loader}({json.dumps(ident)},{json.dumps(urls)});</script>'


def _served_files(run, dashboard_dir: Path) -> List[Tuple[str, bytes]]:
    """Served bytes of every file in a run; ValueError when one changed since it was fingerprinted."""
    collected = []
    for _start, _end, rel, expected_crc in run:
        data, actual_crc = tinh_gon.ban_phuc_vu(dashboard_dir / rel, rel)
        if actual_crc != expected_crc:
            raise ValueError(rel)
        collected.append((rel, data))
    return collected


def _remember(name: str, data: bytes, crc: str) -> None:
    with _lock:
        if name in _bundles:
            return
        if len(_bundles) >= MAX_KEPT:
            oldest = next(iter(_bundles))
            del _bundles[oldest]
        packed = gzip.compress(data, tinh_gon.GZIP_LEVEL, mtime=0)
        _bundles[name] = (data, packed, crc)


def apply(html: str, dashboard_dir: Path) -> Tuple[str, Dict[str, str]]:
    """Return the page with each run swapped for one bundle tag, and the naota-fresh changes.

    The mapping tells root() how to adjust the `naota-fresh` asset list: each bundled file maps to
    None (it drops out) and the bundle maps to its crc. A run with any problem (missing file, read
    error, changed file) is left as separate tags.
    """
    runs = find_runs(html) if enabled() else []
    if not runs:
        return html, {}
    swaps: Dict[str, Optional[str]] = {}
    pieces: List[str] = []
    copied_to = 0
    for run in runs:
        try:
            files = _served_files(run, dashboard_dir)
        except (OSError, ValueError):
            continue
        bundle, crc, ident, _lines = build(files)
        name = ident + '.js'  # loi-may-khach.js looks the line table up by this name
        _remember(name, bundle, crc)
        urls = [f'/static/{rel}?v={file_crc}' for _s, _e, rel, file_crc in run]
        bundle_tag = f'<script src="/static/{PREFIX}{name}?v={crc}"></script>' + _fallback(
            ident, urls
        )
        for start, end, rel, _crc in run:
            pieces.append(html[copied_to:start])
            copied_to = end
            swaps[rel] = None
        pieces.append(bundle_tag)
        swaps[PREFIX + name] = crc
    pieces.append(html[copied_to:])
    return ''.join(pieces), swaps


def get(rel: str) -> Optional[Tuple[bytes, bytes, str]]:
    """(bytes, gzip, crc) of a bundle addressed by its /static/ path (`_bundle/<id>.js`), or None."""
    if not rel.startswith(PREFIX):
        return None
    with _lock:
        return _bundles.get(rel[len(PREFIX) :])


def _warmable(rel: str) -> bool:
    if not rel.endswith(('.js', '.css')):
        return False
    return not any(part.startswith('.') or part == 'node_modules' for part in rel.split('/'))


def warm(dashboard_dir: Path) -> dict:
    """Minify and gzip every dashboard script and stylesheet once, then prune cache entries of files
    that are gone, so the first page after a restart or update finds everything ready.

    Runs on a worker thread at start-up; main.py then renders the page once so the bundle exists too.
    """
    prepared = 0
    for path in sorted(dashboard_dir.rglob('*')):
        try:
            rel = path.relative_to(dashboard_dir).as_posix()
            if not path.is_file() or not _warmable(rel):
                continue
            tinh_gon.gzip_of(path, rel)
        except OSError:
            continue
        prepared += 1
    return {'files': prepared, 'pruned': tinh_gon.prune_disk_cache()}
