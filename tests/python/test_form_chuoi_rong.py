"""An EMPTY form field counts as NOT SENT. That is fastapi's rule, pinned here so nobody is surprised.

Run with: python tests/run.py form_chuoi_rong     (no network)

Found while moving fastapi 0.115.0 -> 0.141.1: a probe went red because posting `path=""` no
longer reached the handler. It turned out to be a semantic change in fastapi, and it applies to
EVERY endpoint that takes a form:

    fastapi 0.115: form bodies read values with a plain `.get()` -> an empty string REACHES THE
                   HANDLER. ("empty means not sent" only applied to query/header/cookie)
    fastapi 0.141: form bodies also go through `_get_multidict_value` -> an empty string is
                   treated as NOT SENT.

The consequence has TWO sides, and the second is the scary one:
  1. `Form(...)` (required) given "" -> 422, the handler never runs. Loud and easy to notice.
  2. `Form(<default>)` given "" -> the handler gets THE DEFAULT, not "". Silent. With
     `Form(None)` where the handler reads None as "leave this field alone", a "clear this field"
     action quietly becomes "keep it": no error, no log, and the user thinks it was cleared.

EVERYTHING was reviewed during the upgrade, and the second side does NOT affect Naota today: all
nine places where the dashboard sends an empty field (`content`, `due`, `endpoint`, mkdir's
`path`, `provider`/`model`/`brain` of sessions/model, `lang` of /stt, `id` of token revoke) land
on fields declared `Form("")`, and with a default of "" receiving "" or the default is the same
thing. Token revoke's `id` is `Form(...)`, but it is only empty when the token row has no id, and
a 422 or the handler's own error both just mean "could not revoke".

This file pins the RULE, so whoever later adds a `Form(None)` endpoint and lets the dashboard
post an empty field to it has a place to read why their field keeps snapping back to the default.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import re
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-formrong-'))

from fastapi import FastAPI, Form  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

failed_checks = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_checks.append(label)


# Part 1: fastapi's rule, measured on a tiny app so Naota's own logic cannot get in the way.
probe_app = FastAPI()


@probe_app.post('/bat-buoc')
def required_field(x: str = Form(...)):
    return {'x': x}


@probe_app.post('/mac-dinh-rong')
def empty_default(x: str = Form('')):
    return {'x': x}


@probe_app.post('/mac-dinh-none')
def none_default(x: str = Form(None)):
    return {'x': x, 'la_none': x is None}


@probe_app.post('/mac-dinh-chu')
def text_default(x: str = Form('MAC_DINH')):
    return {'x': x}


probe = TestClient(probe_app)


def post_empty(path):
    return probe.post(path, data={'x': ''})


refused = post_empty('/bat-buoc')
check('Form(...) given an empty field -> 422, the handler does NOT run', refused.status_code == 422)
check(
    "and the reason is 'missing field', not some other error",
    refused.status_code == 422 and refused.json()['detail'][0]['type'] == 'missing',
)
check(
    'Form(...) given a real value still reaches the handler',
    probe.post('/bat-buoc', data={'x': 'co'}).json() == {'x': 'co'},
)
check(
    "Form('') given an empty field -> the handler gets '' (same as the default, no change)",
    post_empty('/mac-dinh-rong').json() == {'x': ''},
)
check(
    "Form(None) given an empty field -> the handler gets None, NOT ''",
    post_empty('/mac-dinh-none').json().get('la_none') is True,
)
check(
    "Form('MAC_DINH') given an empty field -> the handler gets 'MAC_DINH', NOT ''",
    post_empty('/mac-dinh-chu').json() == {'x': 'MAC_DINH'},
)

# Part 2: the places where the dashboard posts empty fields must declare Form("").
# A true canary: it reads the source, so pointing a new empty post at a Form(None) field turns red.
MAIN_SOURCE = (SERVER / 'main.py').read_text(encoding='utf-8', errors='replace')

# (endpoint path, name of the field the dashboard may send empty)
EMPTY_FIELD_ROUTES = [
    ('/files/write', 'content'),
    ('/files/mkdir', 'path'),
    ('/files/taskadd', 'due'),
    ('/ollama-local/endpoint', 'endpoint'),
    ('/sessions/{session_id}/model', 'model'),
    ('/stt', 'lang'),
]


def form_declaration(route, field):
    """The `Form(...)` text declaring `field` in the handler right under @app.post(route), or None."""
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


for route, field in EMPTY_FIELD_ROUTES:
    declared = form_declaration(route, field)
    check(f"the declaration of field '{field}' at {route} can be read", declared is not None)
    if declared is None:
        continue
    check(
        f"{route}: field '{field}' is Form(\"\") so an empty value stays '' (it is {declared})",
        declared == 'Form("")',
    )

if failed_checks:
    print('\nFAIL:', len(failed_checks), failed_checks)
    raise SystemExit(1)
print('\nOK - form_chuoi_rong')
