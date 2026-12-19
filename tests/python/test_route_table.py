"""Snapshot of the route table: the safety net for splitting main.py into smaller modules.

    python tests/run.py route_table            # compare (what CI runs)
    python tests/run.py route_table --update   # re-take the snapshot after a DELIBERATE route change

Why: phase 4 of the server restructuring moves about 20 groups of routes out of main.py into
their own APIRouter modules. A correct move leaves the route table identical, character for
character, so this test turns "probably fine" into proof, and it also notices a change in the
order routes are registered.

Since fastapi 0.141 included routers are no longer flattened into `app.routes`; they sit inside
a wrapper object, which is why collect_routes() walks recursively (see its docstring).

If this goes red and you did NOT mean to change a route, the last move has a bug: do not
--update. Only --update when you really add, remove or rename an endpoint, and commit the .json
together with that change.

No network. A temporary NAOTA_STATE_DIR keeps real data untouched.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import json
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-routetest-'))

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import main  # noqa: E402

SNAPSHOT = Path(__file__).with_name('route_table.json')
ENDPOINT_TYPES = ('APIRoute', 'APIWebSocketRoute', 'Route', 'WebSocketRoute')


def collect_routes():
    """Everything mounted on the app: Route, WebSocketRoute, Mount and FastAPI's default routes.

    The "order" key is kept because Starlette matches routes in registration order: two tables
    with the same members in a different order can route overlapping paths differently.

    The walk MUST recurse. fastapi 0.115 copied an included router's routes straight into
    `app.routes`, but fastapi 0.141 wraps each `include_router` in an `_IncludedRouter` that holds
    the child routes. The first version of this function looked one level deep, so after the
    upgrade it saw 245 entries instead of 304 and reported 67 routes LOST (/kanban, /reminders,
    /loops, /learn, /packs, /domain, /graph...). Real requests showed all 67 still worked; they
    were simply one level deeper. A one-level walk would quietly stop watching exactly those 67,
    defeating the point of the snapshot.
    """
    entries = []
    visited = set()

    def child_routes(route):
        # Children live on `.routes` (Mount, Router) or on `.original_router.routes`
        # (fastapi 0.141's _IncludedRouter has no `.routes`; that is the only place the 67
        # routes of the eight include_router groups are kept).
        children = getattr(route, 'routes', None)
        if children:
            return children
        return getattr(getattr(route, 'original_router', None), 'routes', None)

    def walk(routes, parent_order=None):
        for route in routes:
            entries.append(
                {
                    'order': len(entries),
                    'type': type(route).__name__,
                    'path': getattr(route, 'path', None),
                    'name': getattr(route, 'name', None),
                    'methods': sorted(getattr(route, 'methods', None) or []),
                    # "trong" is the order of the wrapping route, so a reader of the snapshot can
                    # tell which group a route sits in. None means mounted directly on the app.
                    'trong': parent_order,
                }
            )
            own_order = entries[-1]['order']
            children = child_routes(route)
            # id() guards against routers that someday point at each other. A StaticFiles Mount
            # has `.routes` but it is empty, so it never enters this branch.
            if children and id(route) not in visited:
                visited.add(id(route))
                walk(children, parent_order=own_order)

    walk(main.app.routes)
    return entries


def describe(entry):
    methods = ','.join(entry['methods']) or '-'
    return (
        f'[{entry["order"]:3d}] {entry["type"]:<15} {methods:<20} {entry["path"]}  '
        f'(name={entry["name"]})'
    )


def shadowed_routes(entries):
    """Same path and method registered twice: the later one can never be reached."""
    taken = set()
    duplicates = []
    for entry in entries:
        for method in entry.get('methods') or []:
            slot = (entry['path'], method)
            if slot in taken:
                duplicates.append(f'{method} {entry["path"]}')
            taken.add(slot)
    return duplicates


def write_snapshot(entries):
    # newline="\n" on purpose: this file was regenerated many times while main.py was split, and
    # git stores it with LF. Without forcing it, Windows writes CRLF and `git status` shows the
    # file as dirty after every --update even when nothing changed.
    SNAPSHOT.write_text(
        json.dumps(entries, ensure_ascii=False, indent=1) + '\n',
        encoding='utf-8',
        newline='\n',
    )


def report_differences(saved, current):
    """Print what was lost, added or moved, matching routes by path, methods and type first."""

    def identity(entry):
        return (entry['path'], tuple(entry['methods']), entry['type'])

    saved_by_id = {identity(entry): entry for entry in saved}
    current_by_id = {identity(entry): entry for entry in current}

    lost = [saved_by_id[key] for key in saved_by_id.keys() - current_by_id.keys()]
    gained = [current_by_id[key] for key in current_by_id.keys() - saved_by_id.keys()]
    shifted = []
    for key in saved_by_id.keys() & current_by_id.keys():
        before, after = saved_by_id[key], current_by_id[key]
        if before['order'] != after['order'] or before['name'] != after['name']:
            shifted.append((before, after))

    def by_order(entry):
        return entry['order']

    print(f'FAIL bảng route đổi: {len(saved)} mục -> {len(current)} mục')
    if lost:
        print(f'\n  MẤT {len(lost)} route:')
        for entry in sorted(lost, key=by_order):
            print('   -', describe(entry))
    if gained:
        print(f'\n  THÊM {len(gained)} route:')
        for entry in sorted(gained, key=by_order):
            print('   +', describe(entry))
    if shifted:
        print(f'\n  ĐỔI THỨ TỰ hoặc ĐỔI TÊN {len(shifted)} route:')
        for before, after in sorted(shifted, key=lambda pair: pair[1]['order']):
            print(
                f'   ~ {after["path"]}  order {before["order"]}->{after["order"]}  '
                f'name {before["name"]}->{after["name"]}'
            )
    print('\n  Không cố ý đổi route thì đây là bug của lần bóc vừa rồi.')
    print('  Cố ý đổi thì chạy: python test_route_table.py --update')


def run():
    current = collect_routes()

    # A review once found a new POST /improvement-bundles silently hiding the trial bundle route,
    # so duplicates are refused before any snapshot is compared or written.
    duplicates = shadowed_routes(current)
    if duplicates:
        print(
            'FAIL route trùng đường dẫn và phương thức (route đăng ký sau không bao giờ chạy): '
            + ', '.join(duplicates)
        )
        return 1

    if '--update' in sys.argv:
        write_snapshot(current)
        print(f'Đã chụp lại {len(current)} mục vào {SNAPSHOT.name}')
        print('Nhớ commit file này CHUNG với thay đổi route, kèm lý do trong commit message.')
        return 0

    if not SNAPSHOT.exists():
        print(f'FAIL thiếu {SNAPSHOT.name}. Chạy: python test_route_table.py --update')
        return 1

    saved = json.loads(SNAPSHOT.read_text(encoding='utf-8'))
    if saved != current:
        report_differences(saved, current)
        return 1

    endpoint_count = sum(1 for entry in current if entry['type'] in ENDPOINT_TYPES)
    print(f'ok  bảng route khớp: {len(current)} mục ({endpoint_count} endpoint), đúng thứ tự')
    return 0


if __name__ == '__main__':
    sys.exit(run())
