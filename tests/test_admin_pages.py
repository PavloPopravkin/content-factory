"""Page behavior, isolation, read-only rendering, CSP and the sole approval write path."""
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
import asyncio
import hashlib
import json
from pathlib import Path
import re
import shutil
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
from jinja2 import StrictUndefined
import pytest

from adminkit import Clock, FOREIGN, NOW, XSS, login, seed, settings, snapshot
from content_factory import shabbat
from content_factory.admin import screens, views
from content_factory.admin.app import PLATFORM_SCREENS, TENANT_SCREENS, create_app
from content_factory.admin.auth import Session
from content_factory.config import load_tenant
from content_factory.importers.common import Report, entry_from_plan, process_report, read_receipts
from content_factory.models import ActivePublisher, Asset, Result, Role, Slot
from content_factory.storage import migration_files
from content_factory.storage import ApprovalDenied, ApprovalError, Store, utc_text

CSP = ("frame-ancestors 'self'; default-src 'none'; script-src 'self'; style-src 'self'; "
       "img-src 'self' data:; media-src 'self'; font-src 'self'; connect-src 'self'; form-action 'self'; base-uri 'none'")


@pytest.fixture(scope='module')
def seeded(tmp_path_factory):
    """Seed once per module and copy the file per test: the seed commits hundreds of rows and each commit is an fsync."""
    config = load_tenant(Path(__file__).parents[1] / 'examples/tenants/demo/tenant.yaml')
    config.schedule.blackout = []
    config.schedule.min_gap_minutes = 0
    config.approval.mode = 'auto'
    config.approval.require_for_kinds = []
    directory = tmp_path_factory.mktemp('admin-seed')
    return directory, seed(directory / 'admin.sqlite3', config)


@pytest.fixture
def kit(tmp_path, seeded):
    directory, seeded_ids = seeded
    clock = Clock()
    path = tmp_path / 'admin.sqlite3'
    shutil.copy2(directory / 'admin.sqlite3', path)
    ids = {**seeded_ids, 'seed-dir': str(directory)}  # local asset paths in the copy still point into the seed directory
    app = create_app(path, settings(), clock=clock)
    with TestClient(app, raise_server_exceptions=False) as http:
        yield http, path, clock, ids


def paths(ids, role):
    result = [f'/cf/{name}' for name, roles in TENANT_SCREENS.items() if role in roles]
    if role in {Role.ADMIN, Role.APPROVER}:
        result += [f'/cf/plan/{ids["demo-awaiting"]}', '/cf/plan?week=2026-11-09']
    if role == Role.APPROVER:
        result += [f'/cf/approvals/{ids["demo-awaiting"]}']
    if role == Role.ADMIN:
        result += ['/cf/library?view=history', '/cf/journal?tab=unknown', '/cf/journal?tab=guard', '/cf/journal?tab=events']
    return result


@pytest.mark.parametrize('role', list(Role))
def test_every_tenant_screen_enforces_its_role_and_renders_html(kit, role):
    http, _, clock, ids = kit
    login(http, clock, f'demo-{role}')
    for name, roles in TENANT_SCREENS.items():
        response = http.get(f'/cf/{name}')
        assert response.status_code == (200 if role in roles else 403), (name, response.text)
        if role in roles:
            assert response.headers['content-type'].startswith('text/html')
            assert 'Demo Foundation' in response.text
    for path in paths(ids, role):
        assert http.get(path).status_code == 200, path
    for name in PLATFORM_SCREENS:
        assert http.get(f'/cf/{name}').status_code == 403


def test_only_platform_admin_opens_platform_screens_and_without_a_tenant(kit):
    http, _, clock, _ = kit
    login(http, clock, 'root', 'platform-org')
    for screen in PLATFORM_SCREENS:
        response = http.get(f'/cf/{screen}')
        assert response.status_code == 200 and '<html' in response.text
    for screen in TENANT_SCREENS:
        assert http.get(f'/cf/{screen}').status_code == 403
    assert 'Demo Foundation' in http.get('/cf/tenants').text
    assert 'OTHER' not in http.get('/cf/bots').text


@pytest.mark.parametrize('role', [Role.ADMIN, Role.APPROVER])
def test_tenant_isolation_covers_all_pages_and_foreign_ids_match_missing_ids(kit, role):
    http, _, clock, ids = kit
    login(http, clock, f'demo-{role}')
    for path in paths(ids, role):
        response = http.get(path, params={'tenant': 'other', 'tenant_slug': 'other'}, headers={'X-Tenant': 'other'})
        assert response.status_code == 200
        assert all(marker not in response.text for marker in FOREIGN), path
        assert 'NEVER-RENDER-RAW' not in response.text
        assert 'choosing-not-visible' not in response.text
    prefixes = ['/cf/plan'] + (['/cf/approvals'] if role == Role.APPROVER else [])
    for prefix in prefixes:
        foreign = http.get(f'{prefix}/{ids["other-awaiting"]}', headers={'Accept': 'text/html'})
        missing = http.get(f'{prefix}/not-an-id', headers={'Accept': 'text/html'})
        assert foreign.status_code == missing.status_code == 404
        assert foreign.text == missing.text


def test_xss_is_escaped_for_captions_members_errors_and_success(kit):
    http, path, clock, ids = kit
    for role in (Role.ADMIN, Role.APPROVER):
        login(http, clock, f'demo-{role}')
        pages = [http.get(url).text for url in paths(ids, role)]
        assert any('&lt;script&gt;alert(1)&lt;/script&gt;' in text for text in pages)
        for text in pages:
            assert '<script>alert(1)</script>' not in text
            assert '<img src=x onerror=1>' not in text
    csrf = login(http, clock, 'demo-approver')
    response = post_approval(http, path, ids['demo-awaiting'], csrf)
    assert response.status_code == 200
    assert 'Approved by &lt;script&gt;' in response.text
    assert XSS not in response.text


def test_all_gets_are_read_only_even_for_stale_and_unpinned_media(kit, monkeypatch):
    http, path, clock, ids = kit

    def forbidden(*args, **kwargs):
        raise AssertionError('GET called a mutating Store method')

    # pin_asset stays allowed: the slot sheet hashes copies of the assets in memory; the snapshots below prove that
    # no digest, row or event is stored by a GET.
    for method in ('check_approval', 'register', 'migrate', 'issue_approval_nonce'):
        monkeypatch.setattr(Store, method, forbidden)
    original_hash = Store.content_hash

    def read_hash(self, slot, *, media=None):
        assert media is not None
        return original_hash(self, slot, media=media)

    monkeypatch.setattr(Store, 'content_hash', read_hash)
    for role in (Role.ADMIN, Role.APPROVER):
        login(http, clock, f'demo-{role}')
        before = snapshot(path)
        for url in paths(ids, role):
            response = http.get(url)
            assert response.status_code == 200, (url, response.text)
            assert 'could not be computed' not in response.text, url  # the hash helpers must not fail silently here
            assert str(path.parent) not in response.text and ids['seed-dir'] not in response.text
        assert snapshot(path) == before
    login(http, clock, 'root', 'platform')
    before = snapshot(path)
    for screen in PLATFORM_SCREENS:
        assert http.get(f'/cf/{screen}').status_code == 200
    assert snapshot(path) == before
    assert str(path.parent) not in http.get('/cf/tenants').text and ids['seed-dir'] not in http.get('/cf/tenants').text


@pytest.mark.parametrize('role', [Role.ADMIN, Role.APPROVER])
def test_htmx_fragments_full_pages_and_history_restore(kit, role):
    http, _, clock, ids = kit
    login(http, clock, f'demo-{role}')
    for url in paths(ids, role):
        normal = http.get(url)
        fragment = http.get(url, headers={'HX-Request': 'true'})
        restored = http.get(url, headers={'HX-Request': 'true', 'HX-History-Restore-Request': 'true'})
        assert normal.status_code == fragment.status_code == restored.status_code == 200
        assert '<html' in normal.text and '<html' in restored.text and '<html' not in fragment.text
        for response in (normal, fragment, restored):
            assert 'HX-Request' in response.headers['vary']


def form_for(path, slot_id):
    with Store(path) as store:
        slot = store.get_slot('demo', slot_id)
        return {'slot_version': str(slot.version), 'content_hash': store.content_hash(slot, media=store.media(slot))}


def post_approval(http, path, slot_id, csrf, fields=None):
    response = http.post(f'/cf/approvals/{slot_id}/approve', data=fields or form_for(path, slot_id), headers=csrf)
    assert response.headers['X-CF-Fragment'] == '1'
    assert 'id="approve-panel"' in response.text and '<html' not in response.text
    return response


def test_approve_writes_actor_admin_via_spends_nonce_and_replay_is_409(kit):
    http, path, clock, ids = kit
    csrf = login(http, clock, 'demo-approver')
    sid = ids['demo-awaiting']
    fields = form_for(path, sid)
    result = post_approval(http, path, sid, csrf, fields)
    assert result.status_code == 200 and 'Approved by' in result.text
    assert result.headers['HX-Trigger'] == 'cf:approved'  # admin.js reloads the sheet beside the panel
    assert 'This post is already approved' not in result.text
    with Store(path) as store:
        [record] = store.approvals('demo', sid)
        assert record.actor == ids['demo-actor'] and record.via == 'admin'
        nonce = store.db.execute('SELECT * FROM approval_nonce WHERE tenant_slug=? AND nonce=?', ('demo', record.nonce)).fetchone()
        assert nonce['consumed_at'] is not None
        assert nonce['expires_at'] == (NOW+timedelta(minutes=10)).isoformat()
    before = snapshot(path)
    assert post_approval(http, path, sid, csrf, fields).status_code == 409
    assert snapshot(path) == before


def test_approve_stale_version_and_hash_write_nothing(kit):
    http, path, clock, ids = kit
    csrf = login(http, clock, 'demo-approver')
    sid = ids['demo-awaiting']
    fields = form_for(path, sid)
    with Store(path) as store:
        slot = store.get_slot('demo', sid)
        store.revise('demo', sid, caption='Changed after opening', at=slot.at)
    before = snapshot(path)
    response = post_approval(http, path, sid, csrf, fields)
    assert response.status_code == 409 and 'The post changed after you opened it; review it again' in response.text
    assert snapshot(path) == before
    fields = form_for(path, sid)
    fields['content_hash'] = '0'*64
    assert post_approval(http, path, sid, csrf, fields).status_code == 409
    assert snapshot(path) == before


def test_approve_checks_admin_csrf_cancelled_missed_and_foreign_slot(kit):
    http, path, clock, ids = kit
    csrf = login(http, clock, 'demo-admin')
    assert post_approval(http, path, ids['demo-awaiting'], csrf).status_code == 403
    csrf = login(http, clock, 'demo-approver')
    assert post_approval(http, path, ids['demo-awaiting'], {}).status_code == 403
    assert post_approval(http, path, ids['demo-cancelled'], csrf).status_code == 409
    assert post_approval(http, path, ids['demo-missed'], csrf).status_code == 409
    foreign = http.post(f'/cf/approvals/{ids["other-awaiting"]}/approve', data={}, headers=csrf)
    unknown = http.post('/cf/approvals/unknown/approve', data={}, headers=csrf)
    assert foreign.status_code == unknown.status_code == 404 and foreign.text == unknown.text
    assert foreign.headers['X-CF-Fragment'] == '1'


def test_approver_outside_designated_registry_gets_fragment_and_denial_event(kit):
    http, path, clock, ids = kit
    csrf = login(http, clock, 'demo-approver')
    with Store(path) as store:
        store.remove_approver('demo', ids['demo-actor'])
    response = post_approval(http, path, ids['demo-awaiting'], csrf)
    assert response.status_code == 403
    with Store(path) as store:
        assert not store.approvals('demo', ids['demo-awaiting'])
        assert store.db.execute("SELECT 1 FROM event_log WHERE tenant_slug='demo' AND event='approval_denied'").fetchone()


@pytest.mark.parametrize('error,status,text', [(ApprovalError(XSS), 409, '&lt;script&gt;'),
                                              (ApprovalDenied(XSS), 403, '&lt;script&gt;'),
                                              (ValueError('PRIVATE INTERNAL'), 409, 'review the post again'),
                                              (RuntimeError('PRIVATE INTERNAL'), 503, 'unavailable')])
def test_approval_error_mapping_escapes_domain_errors_and_hides_internals(kit, monkeypatch, error, status, text):
    http, path, clock, ids = kit
    csrf = login(http, clock, 'demo-approver')

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(Store, 'approve', fail)
    response = post_approval(http, path, ids['demo-awaiting'], csrf)
    assert response.status_code == status and text in response.text
    assert 'PRIVATE INTERNAL' not in response.text and XSS not in response.text


@pytest.mark.parametrize('body,status', [(b'x'*4097, 413), (b'\xff', 409), (b'a=1&'*9, 409),
                                        (b'slot_version=1&slot_version=2&content_hash=abc', 409),
                                        (b'slot_version=no&content_hash=abc', 409),
                                        (b'slot_version=1&content_hash=%FF', 409)])
def test_approval_forms_are_bounded_ascii_and_single_valued(kit, body, status):
    http, path, clock, ids = kit
    csrf = login(http, clock, 'demo-approver')
    before = snapshot(path)
    response = http.post(f'/cf/approvals/{ids["demo-awaiting"]}/approve', content=body,
                         headers={**csrf, 'Content-Type': 'application/x-www-form-urlencoded'})
    assert response.status_code == status and response.headers['X-CF-Fragment'] == '1'
    assert snapshot(path) == before


def test_shabbat_banner_all_pages_policy_eight_weeks_and_blocked_plan_slot(kit):
    http, _, clock, ids = kit
    clock.now = datetime(2026, 11, 6, 18, tzinfo=timezone.utc)
    for role in (Role.ADMIN, Role.APPROVER):
        login(http, clock, f'demo-{role}')
        for url in paths(ids, role):
            response = http.get(url)
            assert response.status_code == 200 and 'id="shabbat-banner"' in response.text, url
    login(http, clock)
    policy = http.get('/cf/policy')
    assert policy.text.count('data-cf="policy-week"') == 8
    assert 'Platform baseline' in policy.text and 'Merged window' in policy.text
    slot = http.get(f'/cf/plan/{ids["demo-shabbat"]}')
    assert 'Shabbat not allowed' in slot.text
    login(http, clock, 'root', 'platform')
    assert 'id="shabbat-banner"' in http.get('/cf/bots').text


def test_bad_stored_location_is_displayed_as_error_and_deny_not_500(kit):
    http, path, clock, ids = kit
    login(http, clock)
    with Store(path) as store, store.db:
        config = json.loads(store.db.execute("SELECT config FROM tenant WHERE tenant_slug='demo'").fetchone()[0])
        config['shabbat_locations'][0]['tz'] = 'Unusable/Timezone'
        store.db.execute("UPDATE tenant SET config=? WHERE tenant_slug='demo'", (json.dumps(config),))
    for url in ('/cf/policy', '/cf/plan', '/cf/health', f'/cf/plan/{ids["demo-awaiting"]}'):
        response = http.get(url)
        assert response.status_code == 200, response.text
        assert 'error' in response.text.lower()
    policy = http.get('/cf/policy').text
    assert policy.count('data-cf="policy-week"') == 8
    assert policy.count('data-cf="policy-deny"') == 8
    assert 'evaluated as DENY' in policy and 'Error:' in policy


def test_a_lost_places_file_is_displayed_as_error_and_deny_not_500(kit, places_file):
    http, _, clock, ids = kit
    login(http, clock)
    places_file.path.unlink()
    for url in ('/cf/policy', '/cf/plan', '/cf/health', f'/cf/plan/{ids["demo-awaiting"]}'):
        response = http.get(url)
        assert response.status_code == 200 and 'error' in response.text.lower(), response.text
    policy = http.get('/cf/policy').text
    assert policy.count('data-cf="policy-week"') == 8
    assert policy.count('data-cf="policy-deny"') == 8
    assert 'places file' in policy and 'error_no_baseline' in policy


def test_unexpected_shabbat_exception_also_denies(kit, monkeypatch):
    http, _, clock, ids = kit
    login(http, clock)

    def broken(*args, **kwargs):
        raise RuntimeError(XSS)

    monkeypatch.setattr(views.shabbat, 'check', broken)
    monkeypatch.setattr(views.shabbat, 'window_for', broken)
    for url in ('/cf/policy', '/cf/plan', '/cf/health'):
        response = http.get(url)
        assert response.status_code == 200
        assert 'shabbat-banner' in response.text and XSS not in response.text
    assert 'evaluated as DENY' in http.get('/cf/policy').text


def test_templates_obey_strict_csp_and_all_sprite_ids_exist(kit):
    http, _, clock, ids = kit
    sprite = Path('src/content_factory/admin/static/icons.svg').read_text()
    assert screens.ENV.undefined is StrictUndefined and screens.ENV.autoescape('x.html')
    for user, role in [('demo-admin', Role.ADMIN), ('demo-approver', Role.APPROVER), ('root', None)]:
        login(http, clock, user)
        urls = paths(ids, role) if role else [f'/cf/{name}' for name in PLATFORM_SCREENS]
        for url in urls:
            response = http.get(url)
            assert response.status_code == 200, (url, response.text)
            text = response.text
            assert not re.search(r'<script\b(?![^>]*\bsrc=)', text, re.I)
            hygiene = TemplateHygiene()
            hygiene.feed(text)
            assert not hygiene.errors, hygiene.errors
            assert not re.search(r'\sstyle\s*=|<style\b', text, re.I)
            for icon in re.findall(r'<use href="/cf/static/icons.svg#(ph-[^"]+)"', text):
                assert f'id="{icon}"' in sprite
            for source in re.findall(r'<(?:script|link)\b[^>]*(?:src|href)="([^"]+)"', text):
                assert source.startswith('/cf/static/')


def test_static_assets_are_public_cached_and_pages_have_exact_csp(kit):
    http, _, clock, _ = kit
    for name in ('htmx.min.js', 'admin.css', 'admin.js', 'icons.svg'):
        response = http.get(f'/cf/static/{name}')
        assert response.status_code == 200
        assert response.headers['Cache-Control'] == 'public, max-age=3600'
        assert response.headers['Content-Security-Policy'] == CSP
    login(http, clock)
    response = http.get('/cf/plan')
    assert response.headers['Cache-Control'] == 'no-store'
    assert response.headers['Content-Security-Policy'] == CSP


def test_html_401_403_404_and_json_clients_keep_their_contract(kit):
    http, _, clock, _ = kit
    response = http.get('/cf/plan', headers={'Accept': 'text/html'})
    assert response.status_code == 401 and 'Open this page from Postiz' in response.text
    assert 'text/html' in response.headers['content-type']
    assert http.get('/cf/plan').json() == {'detail': 'authentication required'}
    login(http, clock, 'demo-viewer')
    response = http.get('/cf/plan', headers={'Accept': 'text/html'})
    assert response.status_code == 403 and '<html' in response.text
    assert http.get('/cf/plan').status_code == 403
    missing = http.get('/cf/missing', headers={'Accept': 'text/html'})
    assert missing.status_code == 404 and '<html' in missing.text


def test_plan_models_match_hash_approval_journal_and_read_only_state(kit):
    _, path, _, ids = kit
    with Store(path) as store:
        data = views.tenant_data(store, 'demo')
        rows = {key: views.slot_row(store, 'demo', store.get_slot('demo', ids[f'demo-{key}']), data)
                for key in ('approved', 'awaiting', 'stale', 'imported', 'shabbat')}
        assert [rows[key]['approval'] for key in ('approved', 'awaiting', 'stale', 'imported')] == ['approved', 'awaiting', 'stale', 'stale']
        assert not rows['shabbat']['shabbat']['allowed']
        assert rows['awaiting']['preview_ids'] == ['demo-preview']
        assert rows['awaiting']['refusal']['reasons'] == [XSS]
        assert re.fullmatch('[0-9a-f]{64}', rows['approved']['hash'])
        plan = views.plan_view(store, 'demo', data, {}, NOW)
        assert len(plan['days']) == 7 and plan['week'].weekday() == 0
        assert plan['totals'] == {'slots': 9, 'published': 1, 'planned': 5, 'awaiting': 7, 'approved': 2, 'blocked': 1}
        assert views.plan_view(store, 'demo', data, {'week': 'invalid'}, NOW)['week'] == plan['week']
        history = views.library_view(store, 'demo', {'view': 'history'}, NOW)
        assert len(history['assets']) == 1 and history['assets'][0]['permalink'] == 'https://posts.test/history'
        library = views.library_view(store, 'demo', {}, NOW)
        assert any(a['published'] for a in library['assets'])
        assert len(views.members_view(store, 'demo')['orphans']) == 1
        assert views.inbox_view(store, 'demo', {})['batches'][0]['counts'] == dict(media=1, text=1, voice=1, callback=1)
        assert views.inbox_view(store, 'demo', {})['batches'][0]['errors'] == 1
        assert views.journal_view(store, 'demo', {'tab': 'unknown'})['rows'][0]['row_type'] in {'attempt', 'delivery'}


def test_plan_marks_the_unrecorded_channel_of_a_partly_delivered_post(store, tenant, slot, now):
    second = tenant.channels[0].model_copy(update={"id": "second"})
    tenant.channels.append(second)
    store.register(tenant)
    slot.channel_ids.append(second.id)
    store.add_slot(slot)
    store.checkpoint(store.begin_delivery(slot, slot.channel_ids[0], at=now), Result(state="published"))

    data = views.tenant_data(store, tenant.slug)
    plan = views.plan_view(store, tenant.slug, data, {}, now)
    row, = [item for day in plan["days"] for item in day["slots"]]
    assert plan["totals"]["published"] == 0
    assert row["chips"] == [("not_sent", "no confirmation: second")]

    store.checkpoint(store.begin_delivery(slot, second.id, at=now), Result(state="published"))
    plan = views.plan_view(store, tenant.slug, data, {}, now)
    row, = [item for day in plan["days"] for item in day["slots"]]
    assert plan["totals"]["published"] == 1
    assert row["chips"] == [("published", "published")]


@pytest.fixture
def import_legacy_plan(store, tenant, now, tmp_path):
    template = tenant.channels[0]
    tenant.channels = [template.model_copy(update={"id": channel, "type": channel_type,
                      "active_publisher": ActivePublisher.LEGACY_AUTOPOST})
                       for channel, channel_type in (("tg", "tg_channel"), ("fb", "fb_page"))]
    tenant.approval.mode = "manual"
    store.register(tenant)
    raw = {"id": "legacy-post", "at": now.isoformat(), "kind": "post", "caption": "Legacy post"}

    def apply(result, *, with_plan=True, targets=("tg", "fb")):
        row = {**raw, "channels": list(targets)} if with_plan else raw
        entry = entry_from_plan(row, tmp_path, ZoneInfo(tenant.timezone), [], read_receipts(result, now))
        process_report(tenant, "autopost", Report(entries=[entry]), store=store)
        slot, = store.slots(tenant.slug)
        return slot

    return apply


def test_plan_preserves_known_legacy_targets_without_creating_a_sendable_remainder(store, tenant, now,
                                                                                 import_legacy_plan):
    telegram = {"tg": {"message_id": 9}}
    slot = import_legacy_plan(telegram, with_plan=False)
    data = views.tenant_data(store, tenant.slug)
    assert views.plan_view(store, tenant.slug, data, {}, now)["totals"]["published"] == 1
    deliveries = store.deliveries(tenant.slug, slot.id)

    assert import_legacy_plan(telegram, targets=("tg", "fb", "ig", "unmapped-provider")) == slot
    plan = views.plan_view(store, tenant.slug, data, {}, now)
    row, = [item for day in plan["days"] for item in day["slots"]]
    assert row["channel_ids"] == ["tg", "fb"]
    assert ("not_sent", "no confirmation: fb") in row["chips"]
    assert plan["totals"]["published"] == 0
    session = Session(tenant.slug, "test-org", "test-user", None, False, "test-csrf", now + timedelta(hours=1))
    detail = views.slot_detail(store, session, slot, data, now)
    assert {channel["id"] for channel in detail["channels"]} == {"tg", "fb"}
    assert detail["slot"]["chips"] == row["chips"]
    assert slot.channel_ids == ["tg"]
    assert store.deliveries(tenant.slug, slot.id) == deliveries


def test_plan_merges_legacy_confirmation_with_a_real_factory_delivery(store, tenant, now, import_legacy_plan):
    slot = import_legacy_plan({})
    with store.db:  # model a completed handoff, outside the scope of this read-model test
        store.db.execute("UPDATE channel SET active_publisher='factory' WHERE tenant_slug=? AND id='tg'", (tenant.slug,))
    assert import_legacy_plan({"tg": {"message_id": 8}}) == slot
    assert store.legacy_publications(tenant.slug, [slot.id])[slot.id][1] == set()
    store.checkpoint(store.begin_delivery(slot, "tg", at=now), Result(state="published"))
    data = views.tenant_data(store, tenant.slug)
    assert views.plan_view(store, tenant.slug, data, {}, now)["totals"]["published"] == 0
    deliveries = store.deliveries(tenant.slug, slot.id)

    facebook = {"fb": {"post_id": "page_post"}}
    assert import_legacy_plan(facebook) == slot
    assert views.plan_view(store, tenant.slug, data, {}, now)["totals"]["published"] == 1
    assert store.deliveries(tenant.slug, slot.id) == deliveries
    before = list(store.db.iterdump())
    import_legacy_plan(facebook)
    assert list(store.db.iterdump()) == before


def test_inbox_shows_curator_state_for_current_attempt_and_final_outcome(kit):
    http, path, clock, _ = kit
    login(http, clock)
    assert re.search(r'data-label="Curator">[^<]*<span[^>]+>queued</span>', http.get('/cf/inbox').text)
    with Store(path) as store, store.db:
        store.db.execute("UPDATE curator_job SET state='failed',finished_at=enqueued_at WHERE id='demo-job'")
        store.db.execute("""INSERT INTO curator_job(id,tenant_slug,batch_key,input,input_hash,state,enqueued_at)
            SELECT 'demo-job-2',tenant_slug,'bot:demo-batch:attempt:2',input,input_hash,'queued',enqueued_at
            FROM curator_job WHERE id='demo-job'""")
        store.db.execute("UPDATE bot_batch SET curator_attempt=2 WHERE batch_id='demo-batch'")
        row, = views.inbox_view(store, 'demo', {})['batches']
        assert row['curator_state'] == 'queued'
        store.db.execute("UPDATE bot_batch SET curator_outcome='skipped' WHERE batch_id='demo-batch'")
    assert re.search(r'data-label="Curator">[^<]*<span[^>]+>skipped</span>', http.get('/cf/inbox').text)


def test_hash_failure_disables_approval_without_showing_local_paths(kit, monkeypatch):
    http, path, clock, ids = kit
    login(http, clock, 'demo-approver')

    def broken(*args, **kwargs):
        raise ValueError('/private/server/media/original.jpg')

    monkeypatch.setattr(Store, 'content_hash', broken)
    response = http.get(f'/cf/approvals/{ids["demo-awaiting"]}')
    assert response.status_code == 200
    assert 'Current content hash could not be computed' in response.text
    assert 'data-cf="approve-form"' not in response.text and '/private/server' not in response.text


@pytest.mark.parametrize('value', ['javascript:alert(1)', 'data:image/svg+xml,evil', '//evil.test', 'https://', 'file:///server/path'])
def test_only_absolute_http_https_links_are_exposed(value):
    assert views.public_url(value) is None


@pytest.mark.parametrize('query', [{'page': '-2', 'state': 'DROP TABLE slot'}, {'page': 'bad'}, {'page': '0'}, {'page': '9'*100}])
def test_query_allow_lists_and_pagination_defaults(kit, query):
    http, _, clock, _ = kit
    login(http, clock)
    for url in ('/cf/inbox', '/cf/library', '/cf/journal'):
        response = http.get(url, params=query)
        assert response.status_code == 200 and 'Page 1' in response.text


def test_decisions_compare_hash_with_previous_approval_of_same_slot(kit):
    _, path, _, ids = kit
    with Store(path) as store:
        sid = ids['demo-stale']
        old_hash = store.approvals('demo', sid)[0].content_hash
        record = store.approve('demo', sid, actor=ids['demo-actor'], via='cli', at=NOW)
        model = views.approvals_view(store, 'demo', views.tenant_data(store, 'demo'), NOW)
        current = next(r for r in model['decisions'] if r['id'] == record.id)
        assert current['previous_hash'] == old_hash
        assert current['hash_changed'] and current['current']
        assert not next(r for r in model['decisions'] if r['via'] == 'import')['current']
        older = next(r for r in model['decisions'] if r['slot_id'] == sid and r['id'] != record.id)
        assert not older['current']


def test_channels_read_runtime_publisher_and_health_counts_tenant_only(kit):
    http, path, clock, _ = kit
    login(http, clock)
    with Store(path) as store:
        # Written directly: the handoff itself refuses a channel with an open attempt, and this page must show both.
        with store.db:
            store.db.execute("UPDATE channel SET active_publisher='legacy_autopost' WHERE id='demo-channel'")
        data = views.tenant_data(store, 'demo')
        channels = views.channels_view(store, 'demo', data, NOW)['channels']
        assert channels[0]['active_publisher'] == 'legacy_autopost'
        assert channels[0]['cap'] == 4
        assert channels[0]['delivery_counts'] == {'published': 1, 'unknown': 1}
        health = {r['name']: r for r in views.health_view(store, 'demo', data, NOW)['checks']}
        assert health['Unknown deliveries']['detail'] == '1'
        assert health['Stuck attempts']['detail'] == '1'
        assert "allow=1, deny=1" in health['Guard events (24h)']['detail']
        assert migration_files()[-1][1] in health['Database']['detail']
        assert health['Tick heartbeat']['status'] == 'warn' and health['Tick heartbeat']['detail'] == 'No tick recorded'
        store.beat_start('demo', 'tick', NOW - timedelta(seconds=40))
        store.beat_end('demo', 'tick', NOW - timedelta(seconds=30))
        beat = {r['name']: r for r in views.health_view(store, 'demo', data, NOW)['checks']}['Tick heartbeat']
        assert beat['status'] == 'ok' and '(30 s ago)' in beat['detail']
        store.beat_end('demo', 'tick', NOW - timedelta(seconds=30), 'RuntimeError')
        beat = {r['name']: r for r in views.health_view(store, 'demo', data, NOW)['checks']}['Tick heartbeat']
        assert beat['status'] == 'fail' and 'RuntimeError' in beat['detail']
        store.beat_start('demo', 'tick', NOW - timedelta(minutes=6))
        store.beat_end('demo', 'tick', NOW - timedelta(minutes=5))
        beat = {r['name']: r for r in views.health_view(store, 'demo', data, NOW)['checks']}['Tick heartbeat']
        assert beat['status'] == 'warn' and 'limit is 120 s' in beat['detail']
    assert 'legacy_autopost' in http.get('/cf/channels').text


def test_unsafe_database_urls_never_become_links(kit):
    http, path, clock, _ = kit
    login(http, clock)
    with Store(path) as store, store.db:
        asset = store.get_asset('demo', 'demo-history-asset')
        asset.meta['post']['permalink'] = 'javascript:alert(1)'
        asset.source = '/private/server/photo.jpg'
        store.db.execute('UPDATE asset SET data=? WHERE tenant_slug=? AND id=?', (asset.model_dump_json(), 'demo', asset.id))
        store.db.execute("UPDATE part SET url='javascript:alert(1)' WHERE tenant_slug='demo'")
    for url in ('/cf/library?view=history', '/cf/plan/demo-delivered-slot'):
        text = http.get(url).text
        assert 'javascript:' not in text and '/private/server' not in text


@pytest.mark.parametrize('week', ['not-a-date', '9999-12-31', '0001-01-01', '20261105'])
def test_invalid_and_extreme_week_queries_fall_back_to_current_week(kit, week):
    http, _, clock, _ = kit
    login(http, clock)
    response = http.get('/cf/plan', params={'week': week})
    assert response.status_code == 200 and 'Week of 2026-11-02' in response.text


class TemplateHygiene(HTMLParser):
    def __init__(self):
        super().__init__()
        self.errors = []

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == 'style' or (tag == 'script' and 'src' not in attributes):
            self.errors.append(tag)
        for name in attributes:
            if name.startswith('on') or name == 'style':
                self.errors.append(name)


# --- review of T5.2 (cross-family): history cache, media preview, verified hash, event loop, unknown paging ----------

def test_htmx_history_cache_is_off_so_private_pages_never_reach_local_storage(kit):
    http, _, clock, _ = kit
    login(http, clock, 'demo-admin')
    page = http.get('/cf/plan').text
    config = json.loads(re.search(r"<meta name=\"htmx-config\" content='([^']+)'", page).group(1))
    assert config['historyCacheSize'] == 0 and config['allowEval'] is False
    script = (Path(screens.__file__).parent / 'static' / 'admin.js').read_text()
    assert 'localStorage.removeItem("htmx-history-cache")' in script  # a cache left by an earlier build is dropped
    htmx = (Path(screens.__file__).parent / 'static' / 'htmx.min.js').read_text()
    assert 'historyCacheSize<=0){localStorage.removeItem("htmx-history-cache")' in htmx  # size 0 means: nothing is saved


def local_media(path, tmp_path, asset_id, name, data, tenant='demo'):
    """Point an asset of the test copy at a file of its own, so a test can change the bytes."""
    target = tmp_path / name
    target.write_bytes(data)
    with Store(path) as store:
        asset = store.get_asset(tenant, asset_id)
        asset.source = str(target)
        asset.sha256 = None
        store.update_asset(asset)
    return target


def form_values(html):
    return {name: value for name, value in re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)">', html)}


def test_media_without_stored_digest_is_approved_from_the_hash_the_sheet_showed(kit, tmp_path):
    http, path, clock, ids = kit
    sid, asset_id = ids['demo-unpinned'], ids['demo-unhashed']
    target = local_media(path, tmp_path, asset_id, 'frame.jpg', b'first frame')
    csrf = login(http, clock, 'demo-approver')
    sheet = http.get(f'/cf/approvals/{sid}')
    form = form_values(sheet.text)
    with Store(path) as store:
        expected = store.content_hash(store.get_slot('demo', sid))  # approval's own view: the bytes on disk
    assert form['content_hash'] == expected
    assert f'src="/cf/media/{sid}/{asset_id}"' in sheet.text and 'alt="Photo attached to this post"' in sheet.text
    with Store(path) as store:
        assert store.approvals('demo', sid) == []  # the GET stored nothing
    result = http.post(f'/cf/approvals/{sid}/approve', data=form, headers=csrf)
    assert result.status_code == 200 and 'Approved by' in result.text
    with Store(path) as store:
        [record] = store.approvals('demo', sid)
        assert record.content_hash == expected and store.get_asset('demo', asset_id).sha256 == hashlib.sha256(b'first frame').hexdigest()
    # The file is replaced after approval: the sheet shows the approval is gone and offers the new hash.
    target.write_bytes(b'second frame')
    again = http.get(f'/cf/approvals/{sid}')
    assert 'data-cf="approve-form"' in again.text and form_values(again.text)['content_hash'] != expected
    assert http.post(f'/cf/approvals/{sid}/approve', data=form, headers=csrf).status_code == 409  # old card
    assert http.post(f'/cf/approvals/{sid}/approve', data=form_values(again.text), headers=csrf).status_code == 200
    with Store(path) as store:
        assert len(store.approvals('demo', sid)) == 2


def test_media_route_serves_only_own_slot_files_of_allowed_types(kit, tmp_path):
    http, path, clock, ids = kit
    sid, asset_id = ids['demo-unpinned'], ids['demo-unhashed']
    local_media(path, tmp_path, asset_id, 'frame.jpg', b'PIXELS')
    local_media(path, tmp_path, ids['other-unhashed'], 'foreign.jpg', b'FOREIGN-PIXELS', tenant='other')
    url = f'/cf/media/{sid}/{asset_id}'
    assert http.get(url).status_code == 401
    login(http, clock, 'demo-viewer')
    assert http.get(url).status_code == 403
    login(http, clock, 'demo-contributor')
    assert http.get(url).status_code == 403
    for role in ('admin', 'approver'):
        login(http, clock, f'demo-{role}')
        response = http.get(url)
        assert response.status_code == 200 and response.content == b'PIXELS'
        assert response.headers['content-type'] == 'image/jpeg' and response.headers['content-disposition'] == 'inline'
        assert response.headers['cache-control'] == 'no-store' and response.headers['x-content-type-options'] == 'nosniff'
    missing = http.get(f'/cf/media/{sid}/nope')
    cases = {'asset of another slot': f'/cf/media/{ids["demo-awaiting"]}/{asset_id}',
             'foreign slot': f'/cf/media/{ids["other-unpinned"]}/{ids["other-unhashed"]}',
             'foreign asset in own slot': f'/cf/media/{sid}/{ids["other-unhashed"]}',
             'remote source': f'/cf/media/{ids["demo-awaiting"]}/{ids["demo-photo"]}'}
    for label, case in cases.items():
        response = http.get(case)
        assert response.status_code == 404 and response.text == missing.text, label
        assert 'FOREIGN-PIXELS' not in response.text
    # An extension outside the allow-list is never served, whatever the asset says it is.
    for name in ('page.svg', 'note.html', 'noext'):
        local_media(path, tmp_path, asset_id, name, b'<svg onload=alert(1)>')
        assert http.get(url).status_code == 404, name
    local_media(path, tmp_path, asset_id, 'clip.mp4', b'not an image')  # a photo asset must not serve a video type
    assert http.get(url).status_code == 404


def test_approval_is_refused_while_a_media_file_cannot_be_shown(kit, tmp_path):
    http, path, clock, ids = kit
    sid, asset_id = ids['demo-unpinned'], ids['demo-unhashed']
    local_media(path, tmp_path, asset_id, 'frame.heic', b'heic')
    csrf = login(http, clock, 'demo-approver')
    sheet = http.get(f'/cf/approvals/{sid}')
    assert 'cannot be shown on this page' in sheet.text and 'data-cf="approve-form"' not in sheet.text
    assert 'This file cannot be shown here.' in sheet.text
    before = snapshot(path)
    fields = {'slot_version': '1', 'content_hash': form_for(path, sid)['content_hash']}
    with Store(path) as store:
        fields['content_hash'] = store.content_hash(store.get_slot('demo', sid))
    response = http.post(f'/cf/approvals/{sid}/approve', data=fields, headers=csrf)
    assert response.status_code == 409 and 'cannot be shown on this page' in response.text
    assert snapshot(path) == before


def test_remote_media_is_linked_not_embedded(kit):
    http, _, clock, ids = kit
    login(http, clock, 'demo-approver')
    sheet = http.get(f'/cf/approvals/{ids["demo-awaiting"]}').text
    assert 'href="https://media.test/demo/photo"' in sheet and 'rel="noopener noreferrer"' in sheet
    assert '<img' not in sheet and 'data-cf="approve-form"' in sheet


def test_approval_work_runs_off_the_event_loop(kit, monkeypatch):
    http, path, clock, ids = kit
    csrf = login(http, clock, 'demo-approver')
    seen = {}
    for name in ('issue_approval_nonce', 'approve'):
        original = getattr(Store, name)

        def wrapped(self, *args, _original=original, _name=name, **kwargs):
            try:
                asyncio.get_running_loop()
                seen[_name] = 'event loop'
            except RuntimeError:
                seen[_name] = 'worker thread'
            return _original(self, *args, **kwargs)

        monkeypatch.setattr(Store, name, wrapped)
    assert post_approval(http, path, ids['demo-awaiting'], csrf).status_code == 200
    assert seen == {'issue_approval_nonce': 'worker thread', 'approve': 'worker thread'}


def test_unknown_tab_pages_cover_every_row_of_both_tables(kit, monkeypatch):
    _, path, _, ids = kit
    monkeypatch.setattr(views, 'PAGE_SIZE', 3)
    with Store(path) as store:
        channel = store.get_slot('demo', ids['demo-awaiting']).channel_ids[0]
        for number in range(7):  # more rows than a page in each table, times interleaved and one tie
            slot = Slot(id=f'page-slot-{number}', tenant_slug='demo', at=NOW+timedelta(days=3+number), kind='post', channel_ids=[channel])
            store.add_slot(slot)
            delivery = store.begin_delivery(slot, channel, at=NOW+timedelta(minutes=10*number))
            store.checkpoint(delivery, Result(state='unknown'))
            moment = NOW+timedelta(minutes=10*number if number != 3 else 30+0)  # number 3 ties with the delivery above
            with store.db:
                store.db.execute('INSERT INTO attempt VALUES(?,?,?,?,?,?,?,?,?)',
                                 ('demo', slot.id, channel, f'page-attempt-{number}', f'page-post-{number}', 'send', 'unknown',
                                  moment.isoformat(), (moment+timedelta(minutes=5)).isoformat()))
        everything = {('delivery', r[0]) for r in store.db.execute("SELECT id FROM delivery WHERE tenant_slug='demo' AND state='unknown'")}
        everything |= {('attempt', r[0]) for r in store.db.execute(
            "SELECT postiz_post_id FROM attempt WHERE tenant_slug='demo' AND state IN ('sent','unknown')")}
        seen, page, times = [], 1, []
        while True:
            view = views.journal_view(store, 'demo', {'tab': 'unknown', 'page': str(page)})
            assert len(view['rows']) <= 3
            seen += [(r['row_type'], r['id'] if r['row_type'] == 'delivery' else r['postiz_post_id']) for r in view['rows']]
            times += [r['created_at'] for r in view['rows']]
            if not view['has_next']:
                break
            page += 1
        assert len(everything) >= 15 and len(seen) == len(set(seen)) == len(everything) and set(seen) == everything
        assert times == sorted(times, reverse=True)


def test_unreadable_media_is_judged_with_the_longer_video_lead(kit, monkeypatch):
    """When the media cannot be read the kind is unknown; the sheet must not call a post safe on a photo's 15 minutes."""
    _, path, _, ids = kit
    with Store(path) as store:
        data = views.tenant_data(store, 'demo')
        start = shabbat.check(NOW, data['config']['shabbat_locations']).window.start
        channel = store.get_slot('demo', ids['demo-awaiting']).channel_ids[0]
        slot = Slot(id='edge-slot', tenant_slug='demo', at=start-timedelta(minutes=30), kind='post', channel_ids=[channel],
                    media_ids=[ids['demo-photo']])
        store.add_slot(slot)
        assert views.slot_row(store, 'demo', slot, data)['shabbat']['allowed']  # a photo needs a 15 minute lead

        def broken(*args, **kwargs):
            raise OSError('disk gone')

        monkeypatch.setattr(Store, 'content_hash', broken)
        row = views.slot_row(store, 'demo', slot, data)
        assert row['hash_error'] and row['shabbat']['code'] == 'send_deadline' and not row['shabbat']['allowed']


# --- B3: the plan at a glance (thumbnails, CSP image origins, shadow source line, status chips) --------------------

IMG_CSP = CSP.replace("img-src 'self' data:;", "img-src 'self' data: https://media.test;")


def card(html, slot_id):
    match = re.search(rf'<article[^>]*data-slot-id="{re.escape(slot_id)}".*?</article>', html, re.S)
    assert match, slot_id
    return match.group(0)


def status_chips(html):
    block = re.search(r'data-cf="slot-status">(.*?)</div>', html, re.S).group(1)
    return re.findall(r'<span class="badge (st-[^"]+)">([^<]+)</span>', block)


@pytest.fixture
def img_kit(tmp_path, seeded):
    """The seeded copy behind an app that may show photos from https://media.test."""
    directory, seeded_ids = seeded
    clock = Clock()
    path = tmp_path / 'admin.sqlite3'
    shutil.copy2(directory / 'admin.sqlite3', path)
    app = create_app(path, settings(), clock=clock, img_hosts='https://media.test')
    with TestClient(app, raise_server_exceptions=False) as http:
        yield http, path, clock, dict(seeded_ids)


@pytest.mark.parametrize('value, expected', [
    ('', ()),
    ('  ', ()),
    ('https://yourhelpfund.org.ua', ('https://yourhelpfund.org.ua',)),
    ('HTTPS://Media.Test https://cdn.media.test:8443\thttps://media.test:443 https://media.test',
     ('https://media.test', 'https://cdn.media.test:8443')),
])
def test_image_origins_accept_only_https_origins(value, expected):
    assert views.image_origins(value) == expected


@pytest.mark.parametrize('value', [
    'http://media.test', 'media.test', 'https://media.test/', 'https://media.test/wp-content', 'https://*.media.test',
    'https://media.test;script-src', "'unsafe-inline'", 'data:', 'https://user@media.test', 'https://media.test:0',
    'https://media.test:70000', 'https://-bad.test', 'https://media.test?x=1', 'https://media.test#x', 'https://',
    'https://yourhelpfund.org.ua http://yourhelpfund.org.ua'])
def test_image_origins_refuse_anything_else_and_the_app_does_not_start(value, monkeypatch, tmp_path):
    from content_factory.admin import app as admin_app

    with pytest.raises(ValueError, match='CF_ADMIN_IMG_HOSTS'):
        views.image_origins(value)
    with pytest.raises(ValueError, match='CF_ADMIN_IMG_HOSTS'):
        create_app(tmp_path / 'never-read.sqlite3', settings(), img_hosts=value)
    monkeypatch.setenv('CF_ADMIN_IMG_HOSTS', value)
    with pytest.raises(ValueError, match='CF_ADMIN_IMG_HOSTS'):
        admin_app.app_from_env()  # before the database, the policy API or the auth settings are read


def test_csp_adds_only_the_configured_image_origins(img_kit):
    http, _, clock, _ = img_kit
    assert http.get('/cf/static/admin.css').headers['Content-Security-Policy'] == IMG_CSP
    login(http, clock)
    assert http.get('/cf/plan').headers['Content-Security-Policy'] == IMG_CSP


def add_media(path, slot_id, sources, at=NOW+timedelta(hours=2)):
    """A slot of this week with its own assets, given as (kind, source) pairs in order."""
    with Store(path) as store:
        channel = store.get_slot('demo', 'demo-awaiting-slot').channel_ids[0]
        assets = [Asset(id=f'{slot_id}-asset-{n}', tenant_slug='demo', source=source, kind=kind, sha256='a'*64)
                  for n, (kind, source) in enumerate(sources)]
        with store.db:
            store.db.executemany('INSERT INTO asset VALUES(?,?,?)', [(a.id, 'demo', a.model_dump_json()) for a in assets])
        store.add_slot(Slot(id=slot_id, tenant_slug='demo', at=at, kind='post', channel_ids=[channel],
                            caption='thumbs', media_ids=[a.id for a in assets]))


def test_plan_thumbnails_show_allowlisted_photos_tiles_for_the_rest_and_a_count(img_kit, tmp_path):
    http, path, clock, _ = img_kit
    missing = str(tmp_path / 'legacy' / 'not-here.jpg')
    add_media(path, 'thumbs-slot', [('photo', 'https://media.test/a.jpg'), ('video', 'https://media.test/b.mp4'),
                                    ('photo', 'https://media.test/c.jpg'), ('photo', missing),
                                    ('photo', 'https://media.test/e.jpg')])
    add_media(path, 'tiles-slot', [('photo', 'https://elsewhere.test/a.jpg'), ('photo', 'http://media.test/a.jpg'),
                                   ('photo', 'https://user:pw@media.test/a.jpg'), ('photo', 'https://media.test:8443/a.jpg')])
    add_media(path, 'local-slot', [('photo', missing), ('video', str(tmp_path / 'legacy' / 'clip.mp4'))])
    login(http, clock)
    page = http.get('/cf/plan').text
    thumbs = card(page, 'thumbs-slot')
    assert re.findall(r'<img src="([^"]+)"', thumbs) == ['https://media.test/a.jpg', 'https://media.test/c.jpg']
    assert all('alt=""' in tag and 'loading="lazy"' in tag and 'referrerpolicy="no-referrer"' in tag
               for tag in re.findall(r'<img [^>]+>', thumbs))
    assert 'role="img" aria-label="4 photos, 1 video"' in thumbs
    assert len(re.findall(r'class="thumb thumb-(?:photo|video)"', thumbs)) == 3 and '>+2</span>' in thumbs
    assert '#ph-play' in thumbs and ' media</span>' not in thumbs  # the tiles carry the count
    tiles = card(page, 'tiles-slot')  # another origin, http, credentials, another port: never an <img>
    assert '<img' not in tiles and tiles.count('#ph-image') == 3 and '>+1</span>' in tiles
    local = card(page, 'local-slot')
    assert '<img' not in local and '/cf/media/' not in local and '#ph-image' in local and '#ph-play' in local
    assert 'not-here' not in page and 'clip.mp4' not in page  # local paths are never printed
    # Without an allowlist nothing remote is embedded: those tiles are glyphs, so no CSP refusal and no broken image.
    with TestClient(create_app(path, settings(), clock=clock)) as plain:
        login(plain, clock)
        page = plain.get('/cf/plan').text
        assert '<img' not in card(page, 'thumbs-slot') and '<img' not in card(page, 'tiles-slot')


def approval_card(html, slot_id):
    [match] = [c for c in re.findall(r'<article class="card">.*?</article>', html, re.S) if f'/cf/approvals/{slot_id}"' in c]
    return match


def test_plan_and_approvals_show_the_same_tiles_for_local_photos(kit, tmp_path):
    http, path, clock, ids = kit
    for name in ('a.jpg', 'b.mp4', 'c.heic', 'd.png'):
        (tmp_path / name).write_bytes(name.encode())
    add_media(path, 'local-slot', [('photo', str(tmp_path / 'a.jpg')), ('video', str(tmp_path / 'b.mp4'))])
    add_media(path, 'glyph-slot', [('photo', str(tmp_path / 'gone.jpg')), ('photo', str(tmp_path / 'c.heic')),
                                   ('photo', 'https://media.test/a.jpg')])
    add_media(path, 'many-slot', [('photo', str(tmp_path / 'd.png'))] * 5)
    local_media(path, tmp_path, ids['other-unhashed'], 'foreign.jpg', b'FOREIGN-PIXELS', tenant='other')
    login(http, clock, 'demo-approver')
    plan, approvals = http.get('/cf/plan').text, http.get('/cf/approvals').text

    def strip(html):
        return re.search(r'<div class="thumbs".*?</div>', html, re.S).group(0)

    for slot_id in ('local-slot', 'glyph-slot', 'many-slot'):
        assert strip(card(plan, slot_id)) == strip(approval_card(approvals, slot_id)), slot_id
    local = strip(approval_card(approvals, 'local-slot'))
    url = '/cf/media/local-slot/local-slot-asset-0'
    assert re.findall(r'<img src="([^"]+)"', local) == [url]  # the video keeps its glyph
    assert 'loading="lazy"' in local and 'decoding="async"' in local and 'aria-label="1 photo, 1 video"' in local
    assert '#ph-play' in local and http.get(url).content == b'a.jpg'
    glyphs = strip(approval_card(approvals, 'glyph-slot'))  # a missing file, HEIC, an origin that is not allowlisted
    assert '<img' not in glyphs and glyphs.count('#ph-image') == 3
    # The count is visible only when the tiles do not show every file; otherwise it stays for assistive tech.
    assert '<span class="muted visually-hidden">2 media</span>' in approval_card(approvals, 'local-slot')
    many = approval_card(approvals, 'many-slot')
    assert many.count('<img') == 3 and '>+2</span>' in many and '<span class="muted">5 media</span>' in many
    for page in (plan, approvals):
        assert ids['other-unhashed'] not in page and ids['other-unpinned'] not in page
        assert str(tmp_path) not in page  # local paths are never printed


def test_slot_sheet_embeds_allowlisted_photos_and_never_points_at_a_missing_file(img_kit, tmp_path):
    http, path, clock, _ = img_kit
    add_media(path, 'sheet-slot', [('photo', 'https://media.test/a.jpg'), ('photo', str(tmp_path / 'gone.jpg')),
                                   ('photo', 'https://elsewhere.test/b.jpg')])
    login(http, clock)
    sheet = http.get('/cf/plan/sheet-slot').text
    assert re.findall(r'<img class="media-preview" src="([^"]+)"', sheet) == ['https://media.test/a.jpg']
    assert 'href="https://elsewhere.test/b.jpg"' in sheet and '/cf/media/' not in sheet
    assert 'This file is not on this server' in sheet and 'gone.jpg' not in sheet


def test_slot_sheet_survives_a_source_path_the_os_refuses(img_kit, tmp_path):
    # Review B3 (Sol P2): Path.is_file() raises on a name longer than NAME_MAX; the sheet must still render with its
    # approval panel instead of answering 500.
    http, path, clock, _ = img_kit
    add_media(path, 'long-slot', [('photo', '/' + 'a' * 300 + '.jpg'), ('photo', 'https://media.test/a.jpg')])
    login(http, clock)
    response = http.get('/cf/plan/long-slot')
    assert response.status_code == 200
    assert 'This file is not on this server' in response.text and 'a' * 300 not in response.text
    # The preview route of the same file answers 404 like any missing file, not 500 (review B3 round 2, P3).
    with Store(path) as store:
        long_id = next(a.id for a in store.media(store.get_slot('demo', 'long-slot')) if a.source.startswith('/aaa'))
    assert http.get(f'/cf/media/long-slot/{long_id}').status_code == 404


def set_owner(path, owner, channel=None):
    with Store(path) as store, store.db:
        store.db.execute("UPDATE channel SET active_publisher=? WHERE tenant_slug='demo' AND (? IS NULL OR id=?)",
                         (owner, channel, channel))


def test_shadow_source_line_needs_every_channel_legacy_and_dates_the_newest_import_run(kit):
    http, path, clock, _ = kit
    login(http, clock)
    assert 'data-cf="plan-source"' not in http.get('/cf/plan').text  # factory channels: the factory publishes
    set_owner(path, 'legacy_yourhelp')
    page = http.get('/cf/plan').text
    assert 'Plan from YourHelp autopost, snapshot time not recorded. Read only: the old pipeline publishes.' in page
    with Store(path) as store, store.db:
        for hours in (30, 2):
            store.db.execute('INSERT INTO event_log VALUES(?,?,?,?,?,?,?)', (f'run-{hours}', 'demo', None, None,
                             utc_text(NOW-timedelta(hours=hours)), 'legacy_import_run', '{}'))
        channels = [row[0] for row in store.db.execute("SELECT id FROM channel WHERE tenant_slug='demo' ORDER BY id")]
    line = re.search(r'<p class="page-note" data-cf="plan-source">.*?</p>', http.get('/cf/plan').text, re.S).group(0)
    assert 'Plan from YourHelp autopost, snapshot Thu 5 Nov 10:00 UTC (2 hr ago). Read only' in line
    set_owner(path, 'factory', channels[0])  # one channel already moved to the factory: not a shadow plan any more
    assert 'data-cf="plan-source"' not in http.get('/cf/plan').text
    set_owner(path, 'legacy_autopost')
    assert 'Plan from autopost, snapshot Thu 5 Nov 10:00 UTC' in http.get('/cf/plan').text
    with Store(path) as store, store.db:  # a factory channel known only to the channel table still counts
        store.db.execute("INSERT INTO channel(tenant_slug,id,config,active_publisher) VALUES('demo','db-only','{}','factory')")
    assert 'data-cf="plan-source"' not in http.get('/cf/plan').text


def test_chips_show_approval_only_when_needed_and_planned_differs_from_published(kit):
    http, path, clock, ids = kit
    login(http, clock)
    page = http.get('/cf/plan').text

    def chips(slot):
        return status_chips(card(page, ids[f'demo-{slot}']))

    assert chips('awaiting') == [('st-awaiting', 'awaiting approval'), ('st-planned', 'planned')]
    assert chips('stale') == [('st-stale', 're-approval needed'), ('st-planned', 'planned')]
    assert chips('delivered') == [('st-approved', 'approved'), ('st-published', 'published')]
    assert chips('cancelled') == [('st-awaiting', 'awaiting approval'), ('st-cancelled', 'cancelled')]
    assert chips('missed') == [('st-awaiting', 'awaiting approval'), ('st-missed', 'missed')]
    assert 'class="slot is-planned"' in card(page, ids['demo-awaiting'])
    assert 'is-planned' not in card(page, ids['demo-delivered']) + card(page, ids['demo-missed'])
    assert '>Awaiting approval<' in page and 'class="hash muted"' in page
    clock.now = NOW+timedelta(minutes=90)  # the awaiting post's time has passed and nothing was delivered
    page = http.get('/cf/plan').text
    assert chips('awaiting') == [('st-awaiting', 'awaiting approval'), ('st-not_sent', 'not sent')]
    # An auto-approval tenant has nothing to approve: no approval chip, no approval stats, no approval hash.
    with Store(path) as store, store.db:
        store.db.execute("""UPDATE tenant SET config=json_set(config, '$.approval.mode', 'auto',
            '$.approval.require_for_kinds', json('[]')) WHERE tenant_slug='demo'""")
    clock.now = NOW
    page = http.get('/cf/plan').text
    for text in ('not required', 'awaiting approval', 're-approval needed', '>Awaiting approval<', '>Approved<',
                 'class="hash muted"'):
        assert text not in page, text
    assert chips('awaiting') == [('st-planned', 'planned')] and chips('delivered') == [('st-published', 'published')]
    assert re.findall(r'<span class="stat-label">([^<]+)</span>', page) == ['Posts', 'Published', 'Planned', 'Blocked by Shabbat']
    sheet = http.get(f'/cf/plan/{ids["demo-delivered"]}').text
    assert status_chips(sheet) == [('st-published', 'published')] and 'not required' not in sheet


def test_shadow_slot_sheet_shows_the_post_and_hides_approval_and_hash_machinery(img_kit, tmp_path):
    http, path, clock, ids = img_kit
    add_media(path, 'shadow-sheet', [('photo', 'https://media.test/a.jpg'), ('video', str(tmp_path / 'gone.mp4')),
                                     ('video', 'https://elsewhere.test/b.mp4')])
    noise = ('Approve this post', 'Only approvers may approve this post.', 'Current content hash could not be computed.',
             '<dt>Current hash</dt>', '<dt>Approved hash</dt>', 'Hashed</span>', '? × ?', 'Approval history',
             '<dt>Version</dt>', 'Active publisher', 'Guard checks for this post will appear here.')
    login(http, clock)  # an admin: the approve panel says "Only approvers may approve this post."
    factory = http.get('/cf/plan/shadow-sheet').text
    for text in noise:  # a factory tenant: these rows are real safety signals and stay
        assert text in factory, text
    assert 'sheet-solo' not in factory and 'data-cf="legacy-publisher"' not in factory
    set_owner(path, 'legacy_yourhelp')
    with Store(path) as store, store.db:  # YourHelp stays on auto approval (B1)
        store.db.execute("""UPDATE tenant SET config=json_set(config, '$.approval.mode', 'auto',
            '$.approval.require_for_kinds', json('[]')) WHERE tenant_slug='demo'""")
    sheet = http.get('/cf/plan/shadow-sheet').text
    for text in noise:
        assert text not in sheet, text
    assert 'id="approve-panel"' not in sheet and 'class="sheet sheet-solo"' in sheet
    assert 'Published by the old pipeline (YourHelp autopost), not by the factory.' in sheet
    assert '>thumbs</p>' in sheet and '<dt>When</dt>' in sheet and '<dt>Kind</dt>' in sheet
    assert status_chips(sheet) == [('st-planned', 'planned')] and '<h2>Deliveries</h2>' in sheet
    assert re.findall(r'<img class="media-preview" src="([^"]+)"', sheet) == ['https://media.test/a.jpg']
    assert sheet.count('The video file stays in the old pipeline.') == 2 and 'gone.mp4' not in sheet
    assert 'class="thumb thumb-video"' in sheet and '/cf/media/' not in sheet
    assert re.findall(r'<a href="([^"]+)"[^>]*>Open the (\w+) at its source', sheet) == [
        ('https://media.test/a.jpg', 'photo'), ('https://elsewhere.test/b.mp4', 'video')]
    assert 'shadow-sheet-asset-0' not in sheet  # asset ids are factory internals
    # The plan card of the same post carries no hash noise either.
    assert 'alert-bad' not in card(http.get('/cf/plan').text, 'shadow-sheet')
    # An approver of a shadow tenant sees the same read-only sheet: nothing to approve here.
    login(http, clock, 'demo-approver')
    for url in ('/cf/plan/shadow-sheet', f'/cf/approvals/{ids["demo-awaiting"]}'):
        page = http.get(url).text
        assert 'id="approve-panel"' not in page and 'Approval history' not in page, url


def test_hover_styles_apply_only_where_a_pointer_hovers():
    """A phone keeps :hover on the last tapped card, which then looks selected while its neighbours do not."""
    css = (Path(__file__).parents[1] / 'src/content_factory/admin/static/admin.css').read_text()
    lines = [line for line in css.splitlines() if ':hover' in line and not line.startswith('/*')]
    assert lines and all(line.startswith('@media (hover: hover) {') for line in lines), lines
