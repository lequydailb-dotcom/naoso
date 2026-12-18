"""FastAPI treats an EMPTY form field as NOT SENT. This file pins that rule so it surprises no one.

    python tests/run.py form_chuoi_rong     (no network)

Found while upgrading fastapi from 0.115.0 to 0.141.1: one check went red because posting
`path=""` no longer reached the handler. The cause is a change in fastapi's semantics, and it
applies to EVERY endpoint that takes form data:

    fastapi 0.115: the form body is read with a plain `.get()`, so "" REACHES the handler.
                   (the "empty means absent" rule covered only query/header/cookie)
    fastapi 0.141: the form body also goes through `_get_multidict_value`, so "" is treated as
                   NOT SENT.

There are two consequences, and the second is the dangerous one:
  1. A required `Form(...)` that receives "" answers 422 and never runs the handler. Loud and
     easy to notice.
  2. A `Form(<default>)` that receives "" hands the handler the DEFAULT, not "". Silent. If the
     field is `Form(None)` and the handler reads None as "leave this field alone", then
     "clear this box" quietly becomes "keep it": no error, no log, and the user thinks it is gone.

The whole codebase was audited during the upgrade, and the second case does NOT touch Naota
today. All nine places where the dashboard posts an empty field (`content`, `due`, `endpoint`,
`path` of mkdir, `provider`/`model`/`brain` of sessions/model, `lang` of /stt, `id` of token
revoke) land on fields declared `Form("")`, and with a default of "" receiving "" or receiving the
default is the same thing. The token-revoke `id` is `Form(...)`, but it is only empty when the
token row has no id, and a 422 or a handler error both mean "could not revoke".

So this file records the RULE: whoever later adds a `Form(None)` endpoint and lets the dashboard
post an empty box to it has a place to read why their field keeps snapping back to the default.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import re
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-formrong-'))

from fastapi import FastAPI, Form  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

_failures = []


def expect(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _failures.append(name)


# -- 1. fastapi's own rule, measured on a tiny app so Naota's logic cannot interfere --
probe_app = FastAPI()


@probe_app.post('/required')
def required_field(x: str = Form(...)):
    return {'x': x}


@probe_app.post('/default-empty')
def empty_default(x: str = Form('')):
    return {'x': x}


@probe_app.post('/default-none')
def none_default(x: str = Form(None)):
    return {'x': x, 'is_none': x is None}


@probe_app.post('/default-text')
def text_default(x: str = Form('DEFAULT')):
    return {'x': x}


probe = TestClient(probe_app)


def post_x(route, value):
    return probe.post(route, data={'x': value})


required_empty = post_x('/required', '')
expect(
    'Form(...) given an empty box -> 422, the handler never runs', required_empty.status_code == 422
)
expect(
    "and the reason is 'missing field', not some other error",
    required_empty.status_code == 422 and required_empty.json()['detail'][0]['type'] == 'missing',
)
expect(
    'Form(...) given a real value still reaches the handler',
    post_x('/required', 'co').json() == {'x': 'co'},
)
expect(
    "Form('') given an empty box -> handler gets '' (same as the default, so nothing changes)",
    post_x('/default-empty', '').json() == {'x': ''},
)
expect(
    "Form(None) given an empty box -> handler gets None, NOT ''",
    post_x('/default-none', '').json().get('is_none') is True,
)
expect(
    "Form('DEFAULT') given an empty box -> handler gets 'DEFAULT', NOT ''",
    post_x('/default-text', '').json() == {'x': 'DEFAULT'},
)

# -- 2. Every field the dashboard posts empty must be declared Form("") in main.py --
# A real canary: it reads the source, so pointing an empty post at a Form(None) field turns red.
MAIN_SOURCE = (SERVER / 'main.py').read_text(encoding='utf-8', errors='replace')

# (endpoint path, form field the dashboard may send empty)
EMPTY_POSTS = [
    ('/files/write', 'content'),
    ('/files/mkdir', 'path'),
    ('/files/taskadd', 'due'),
    ('/ollama-local/endpoint', 'endpoint'),
    ('/sessions/{session_id}/model', 'model'),
    ('/stt', 'lang'),
]


def form_declaration(route, field):
    """The `Form(...)` text that declares `field` in the handler right under @app.post(route).

    None when the route or the field cannot be found.
    """
    handler = re.search(
        r'@app\.post\("'
        + re.escape(route)
        + r'"\)\s*\n(?:async )?def [^(]+\((.*?)\)\s*(?:->[^:]+)?:',
        MAIN_SOURCE,
        re.S,
    )
    if not handler:
        return None
    parameter = re.search(re.escape(field) + r'\s*:\s*[^=,]+=\s*(Form\([^)]*\))', handler.group(1))
    return parameter.group(1) if parameter else None


for route, field in EMPTY_POSTS:
    declared = form_declaration(route, field)
    expect(f"found the declaration of '{field}' at {route}", declared is not None)
    if declared is not None:
        expect(
            f"{route}: '{field}' is declared Form(\"\") so an empty box stays '' (now {declared})",
            declared == 'Form("")',
        )

if _failures:
    print('\nFAIL:', len(_failures), _failures)
    raise SystemExit(1)
print('\nOK - form_chuoi_rong')
