"""Route groups split out of main.py.

Every module here follows the pattern the feature modules already use (reminders.py, tasks.py,
self_improve.py, learn.py): build an APIRouter, then have `register(app, deps)` call
`app.include_router(router)`.

Two rules are mandatory; breaking either fails in ways that are hard to spot:

1. Never `import main`. main.py assembles the app and imports these modules, so importing it back
   creates a cycle. Anything needed from main arrives through `deps` (dependency injection), the
   same way the feature modules receive it.

2. Each `register(app, ...)` call in main.py must sit exactly where the route block it replaced
   used to be. Starlette matches routes in registration ORDER, and tests/python/route_table.json
   pins that order as well, so a misplaced call turns the route table test red even when the app
   still runs.
"""
