"""Connections page, block B: the one-stop Google group, wizard steps and reusing client keys.

Run: python tests/run.py connect_group
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import os
import tempfile

# One test creates a real connection; keep its store out of server/ when this file runs alone.
os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-connect-group-'))

import mcp_catalog  # noqa: E402
import mcp_store  # noqa: E402

EM_DASH = '\u2014'

GOOGLE_GROUP = {
    'google-workspace',
    'google-tasks',
    'google-calendar',
    'gmail',
    'google-keep',
    'google-sheets',
}
NEEDS_WIZARD_STEPS = {'google-workspace', 'google-tasks', 'google-calendar', 'gmail', 'google-keep'}


def catalog_by_id():
    return {entry['id']: entry for entry in mcp_catalog.public_catalog()}


def catalog_with_steps():
    return [entry for entry in mcp_catalog.public_catalog() if entry.get('steps')]


def test_google_group_has_every_member():
    catalog = catalog_by_id()
    members = {cid for cid, entry in catalog.items() if entry.get('group') == 'google'}
    assert members == GOOGLE_GROUP
    # Google Ads stays outside the group: it belongs with advertising, a different mental model.
    assert catalog['google-ads'].get('group', '') == ''


def test_each_group_member_has_a_group_line():
    catalog = catalog_by_id()
    for cid in GOOGLE_GROUP:
        line = catalog[cid].get('group_line', '')
        assert line, cid
        assert len(line) <= 120, f'{cid}: group_line too long ({len(line)})'
        assert EM_DASH not in line, f'{cid}: group_line has an em dash'


def test_required_connectors_have_steps():
    # This list once also named meta-ads-graph and facebook-pages. Those templates moved to the
    # store repo, and the "has steps" check moved with them into `tools/kiem-tra.py` there, which
    # runs over EVERY pack in the store, so it covers more than two hard-coded names here.
    catalog = catalog_by_id()
    for cid in NEEDS_WIZARD_STEPS:
        assert catalog[cid].get('steps'), f'{cid}: no wizard steps'


# Length cap for ONE wizard step. It guards against a single step swelling into a whole guide;
# it is NOT a layout limit: .conn-steps is a plain <li> that wraps freely with no truncation or
# line-clamp (checked in console.css). The old cap of 260 dates from when steps were short. Since
# then nine Facebook/Google steps grew, each added sentence answering a real user incident
# ('URL bị chặn', 'Invalid Scopes', 'Miền ứng dụng'). This test NEVER ran in CI (no __main__
# block), so nobody saw them cross the cap. Trimming back to the old number would throw away the
# very text that rescues users, so the cap was raised instead.
STEP_TEXT_MAX = 450

# "redirect" is the Redirect URI copy box; "domain" is the domain copy box for a VPS install that
# console.js builds with domainCopyBox(). The list was written when only the Redirect URI box
# existed, and since the test never ran nobody saw it fall behind the UI.
ALLOWED_COPY_BOXES = ('', 'redirect', 'domain')


def test_steps_follow_the_schema():
    """Checks EVERY connector that has steps, not only the Google group, so a new connector with
    steps is covered automatically."""
    for entry in catalog_with_steps():
        cid = entry['id']
        steps = entry['steps']
        assert len(steps) >= 4, f'{cid}: too few steps'
        for index, step in enumerate(steps):
            where = f'{cid} step {index}'
            assert step.get('text', '').strip(), f'{where}: no text'
            assert (
                len(step['text']) <= STEP_TEXT_MAX
            ), f'{where}: text too long ({len(step["text"])}/{STEP_TEXT_MAX})'
            assert EM_DASH not in step['text'], f'{where}: em dash'
            if step.get('link'):
                assert step['link'].startswith('https://'), f'{where}: link is not https'
                assert step.get('link_label', '').strip(), f'{where}: a link needs a label'
            assert step.get('copy', '') in ALLOWED_COPY_BOXES, f'{where}: unknown copy box'


def test_byo_oauth_has_one_redirect_step():
    """A bring-your-own OAuth connector needs exactly ONE step with the Redirect URI copy box:
    without it the user does not know what to paste, with two it gets confusing."""
    catalog = catalog_by_id()
    for cid in ('google-calendar', 'gmail'):
        redirect_steps = [step for step in catalog[cid]['steps'] if step.get('copy') == 'redirect']
        assert len(redirect_steps) == 1, cid


def test_steps_keep_every_setup_link():
    """When steps exist the old setup-links block is hidden, so every setup link must reappear in
    the steps or its button silently disappears (this nearly happened to Facebook)."""
    for entry in catalog_with_steps():
        step_links = {step.get('link') for step in entry['steps'] if step.get('link')}
        for setup_link in (entry.get('setup') or {}).get('links', []):
            assert (
                setup_link['url'] in step_links
            ), f"{entry['id']}: setup link '{setup_link['label']}' missing from steps"


def test_public_catalog_hides_internal_rules():
    """steps and group are display fields; they must not drag along internal validate/arg_rules."""
    for entry in mcp_catalog.public_catalog():
        assert 'validate' not in entry and 'arg_rules' not in entry


# reuse_client_fields: the server copies keys from another connection.

GOOGLE_DONOR = {
    'group': 'google',
    'auth': {'fields': [{'key': 'client_id'}, {'key': 'client_secret'}]},
}


def google_target():
    field_keys = ('client_id', 'client_secret', 'user_email')
    return {'group': 'google', 'auth': {'fields': [{'key': key} for key in field_keys]}}


def lend_from(monkeypatch, secrets, donor=GOOGLE_DONOR):
    """Pretend the named donor connection holds `secrets` and is built from `donor`."""
    monkeypatch.setattr(mcp_store, 'connection_secrets', lambda cid: secrets)
    monkeypatch.setattr(mcp_store, 'donor_connector', lambda cid: donor)


def test_reuse_copies_both_client_keys(monkeypatch):
    lend_from(
        monkeypatch,
        {'client_id': 'abc.apps', 'client_secret': 'GOCSPX-x', 'api_key': 'leak-me-not'},
    )
    copied = mcp_store.reuse_client_fields(google_target(), {}, 'src1')
    assert copied == {'client_id': 'abc.apps', 'client_secret': 'GOCSPX-x'}


def test_reuse_keeps_what_the_user_typed(monkeypatch):
    lend_from(monkeypatch, {'client_id': 'cu.apps', 'client_secret': 'GOCSPX-cu'})
    merged = mcp_store.reuse_client_fields(google_target(), {'client_id': 'moi.apps'}, 'src1')
    assert merged['client_id'] == 'moi.apps'  # typed by the user, kept
    assert merged['client_secret'] == 'GOCSPX-cu'  # missing, so borrowed


def test_reuse_only_copies_fields_the_target_accepts(monkeypatch):
    lend_from(monkeypatch, {'client_id': 'abc', 'client_secret': 'x'})
    api_key_only = {'group': 'google', 'auth': {'fields': [{'key': 'api_key'}]}}
    assert mcp_store.reuse_client_fields(api_key_only, {}, 'src1') == {}


def test_reuse_without_a_donor_changes_nothing():
    typed = {'client_id': 'a'}
    assert mcp_store.reuse_client_fields(google_target(), typed, '') == typed


# Key family: every Google service lends and borrows, whichever card it sits on.

GOOGLE_KEY_FAMILY = GOOGLE_GROUP | {'google-ads', 'google-analytics', 'google-search-console'}


def test_every_google_connector_is_in_the_google_key_family():
    catalog = catalog_by_id()
    for cid in GOOGLE_KEY_FAMILY:
        assert catalog[cid].get('key_family') == 'google', cid


def test_key_family_order_and_who_stays_out():
    family = mcp_catalog.key_family
    assert family({'key_family': 'google', 'group': 'x'}) == 'google'  # explicit value wins
    assert family({'group': 'cloudflare'}) == 'cloudflare'  # then the display group
    assert family({'auth': {'provider': 'google'}}) == 'google'  # Ads, Analytics, Merchant Center
    # Meta and Slack keys are app keys with their own settings; nothing says they carry over.
    assert family({'auth': {'provider': 'meta'}}) == ''
    assert family({'auth': {'provider': 'slack'}}) == ''
    assert family(None) == ''


def test_reuse_from_calendar_into_analytics(monkeypatch):
    """The owner's case: Analytics lives outside the Google card and could not borrow the key."""
    lend_from(monkeypatch, {'client_id': 'cal.apps', 'client_secret': 'GOCSPX-cal'})
    borrowed = mcp_store.reuse_client_fields(
        mcp_catalog.get('google-analytics'), {}, 'calendar-conn'
    )
    assert borrowed.get('client_id') == 'cal.apps' and borrowed.get('client_secret') == 'GOCSPX-cal'


def test_reuse_refused_across_families(monkeypatch):
    """The browser only names a connection, so a donor from another family must not pour its
    secret in."""
    meta_app = {
        'auth': {'provider': 'meta', 'fields': [{'key': 'client_id'}, {'key': 'client_secret'}]}
    }
    lend_from(monkeypatch, {'client_id': 'meta-app', 'client_secret': 'meta-secret'}, meta_app)
    gmail = mcp_catalog.get('gmail')
    assert mcp_store.reuse_client_fields(gmail, {}, 'meta-conn') == {}
    # Nothing at all when the named connection does not exist.
    monkeypatch.setattr(mcp_store, 'donor_connector', lambda cid: None)
    assert mcp_store.reuse_client_fields(gmail, {}, 'gone') == {}


def test_reuse_service_account_from_sheets_into_search_console(monkeypatch):
    service_account = '{"type": "service_account", "client_email": "bot@x.iam.gserviceaccount.com"}'
    lend_from(
        monkeypatch,
        {'service_account': service_account, 'folder_id': 'FOLDER'},
        mcp_catalog.get('google-sheets'),
    )
    borrowed = mcp_store.reuse_client_fields(
        mcp_catalog.get('google-search-console'), {}, 'sheets-conn'
    )
    assert borrowed == {'service_account': service_account}  # folder id is a Sheets setting


def test_donor_connector_reads_the_real_connection():
    conn_id, err = mcp_store.add_connection(
        'google-calendar',
        {
            'label': 'donor test',
            'auth': 'oauth',
            'fields': {'client_id': 'a', 'client_secret': 'b'},
        },
    )
    assert conn_id and not err
    try:
        assert (mcp_store.donor_connector(conn_id) or {}).get('id') == 'google-calendar'
        assert mcp_store.donor_connector('no-such-connection') is None
        assert mcp_store.donor_connector('') is None
    finally:
        mcp_store.delete_connection(conn_id)


if __name__ == '__main__':
    # CI runs EACH FILE as a script (`python tests/python/test_x.py`), not through pytest.
    # Without this block the file only defines functions and exits 0: "green" without a single
    # assertion having run. Seven files were once like that, and four of their assertions were RED
    # with nobody aware (see CHANGELOG).
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
