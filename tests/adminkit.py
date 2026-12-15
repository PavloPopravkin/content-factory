"""Deterministic two-tenant fixtures exercise pages without reaching any external service."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient
import jwt

from content_factory.admin.auth import CSRF_HEADER, AuthSettings, link_postiz_user
from content_factory.config import Tenant
from content_factory.models import Asset, BotBinding, Member, Part, Result, Role, Slot
from content_factory.storage import Store, Via, utc_text

NOW = datetime(2026, 11, 5, 12, tzinfo=timezone.utc)
SECRET = 'pages-test-secret-' * 3
XSS = '<script>alert(1)</script> "><img src=x onerror=1>'
FOREIGN = ('OTHER-unique-caption', 'OTHER-unique-member', 'OTHER-unique-asset', 'other-unique-channel', 'OTHER-unique-batch')


class Clock:
    def __init__(self, now: datetime = NOW):
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def settings() -> AuthSettings:
    return AuthSettings(jwt_secret=SECRET.encode(), cookie_secure=False, platform_admins=frozenset({'root'}))


def login(http: TestClient, clock: Clock, user: str = 'demo-admin', org: str = 'org-a') -> dict[str, str]:
    claims = {'sub': user, 'org': org, 'iss': 'postiz-cf', 'aud': 'content-factory', 'jti': uuid4().hex,
              'iat': int(clock.now.timestamp()), 'exp': int(clock.now.timestamp())+60}
    response = http.post('/cf/sso', data={'token': jwt.encode(claims, SECRET, algorithm='HS256')}, follow_redirects=False)
    assert response.status_code == 303, response.text
    return {CSRF_HEADER: http.get('/cf/session').json()['csrf']}


def seed(path: Path, tenant: Tenant) -> dict[str, str]:
    ids = {}
    with Store(path) as store:
        store.migrate()
        for slug, org in [('demo', 'org-a'), ('other', 'org-b')]:
            config = tenant.model_copy(deep=True)
            config.slug, config.name = slug, f'{slug.title()} Foundation'
            config.postiz_org_id = org
            config.postiz_api_key_ref = f'{slug.upper()}_POSTIZ_KEY'
            config.approval.mode = 'manual'
            config.approval.require_for_kinds = []
            config.channels[0].id = 'demo-channel' if slug == 'demo' else FOREIGN[3]
            config.schedule.per_channel_caps = {config.channels[0].id: 4}
            store.register(config)
            for number, role in enumerate(Role, start=1):
                member = Member(tenant_slug=slug, tg_user_id=number, role=role, language='en',
                                display_name=(XSS if slug == 'demo' and role == Role.APPROVER else
                                              FOREIGN[1] if slug == 'other' else f'Demo {role}'))
                store.add_member(member)
                link_postiz_user(store, slug, member.id, f'{slug}-{role}')
                if role == Role.APPROVER:
                    store.add_approver(slug, f'tg:{number}', at=NOW)
                    ids[f'{slug}-actor'] = f'tg:{number}'
                    ids[f'{slug}-approver-member'] = member.id
                if role == Role.CONTRIBUTOR:
                    ids[f'{slug}-member'] = member.id
            store.add_approver(slug, 'tg:9999', at=NOW)
            for kind in ('photo', 'video', 'history', 'unhashed'):
                aid = FOREIGN[2] if slug == 'other' and kind == 'photo' else f'{slug}-{kind}-asset'
                local_path = path.parent / f'{slug}-{kind}.jpg'
                source = f'https://media.test/{slug}/{kind}'
                if kind == 'unhashed':
                    local_path.write_bytes(b'local media must never be pinned by a page')
                    source = str(local_path)
                asset = Asset(id=aid, tenant_slug=slug, source=source, kind='video' if kind == 'video' else 'photo',
                              origin='history' if kind == 'history' else 'bot', size=2048, width=1080, height=1350,
                              duration=12 if kind == 'video' else None, captured_at=NOW-timedelta(days=1),
                              sha256=None if kind == 'unhashed' else 'a'*64,
                              meta={'tags': ['bathroom'], 'derivatives': ['ig_4x5'],
                                    'post': {'platform': 'facebook', 'permalink': 'https://posts.test/history'}})
                # Seed an unpinned existing row directly: Store.add_asset intentionally pins local files.
                with store.db:
                    store.db.execute('INSERT INTO asset VALUES(?,?,?)', (asset.id, slug, asset.model_dump_json()))
                ids[f'{slug}-{kind}'] = aid
            for number, state in enumerate(('awaiting', 'approved', 'stale', 'cancelled', 'delivered', 'shabbat', 'next', 'missed', 'unpinned', 'imported')):
                at = NOW+timedelta(hours=number+1)
                if state == 'shabbat':
                    at = datetime(2026, 11, 6, 18, tzinfo=timezone.utc)
                elif state == 'next':
                    at += timedelta(weeks=1)
                sid = f'{slug}-{state}-slot'
                slot = Slot(id=sid, tenant_slug=slug, at=at, kind='post', channel_ids=[config.channels[0].id],
                            caption=(FOREIGN[0] if slug == 'other' else f'{state} {XSS}'),
                            media_ids=[ids[f'{slug}-unhashed' if state == 'unpinned' else f'{slug}-photo']])
                store.add_slot(slot)
                if state in {'approved', 'stale', 'delivered'}:
                    store.approve(slug, sid, actor=ids[f'{slug}-actor'], via=Via.CLI, at=NOW-timedelta(minutes=2))
                if state == 'stale':
                    store.revise(slug, sid, caption=slot.caption+' revised', at=slot.at)
                if state == 'imported':
                    with store.db:
                        store.db.execute('INSERT INTO approval VALUES(?,?,?,?,?,?,?,?,?)',
                                         (uuid4().hex, slug, sid, 1, 'b'*64, 'legacy', 'import', None, utc_text(NOW)))
                if state == 'cancelled':
                    store.cancel(slug, sid)
                if state == 'missed':
                    store.miss(slot)
                if state in {'delivered', 'shabbat'}:
                    delivery = store.begin_delivery(slot, config.channels[0].id, at=NOW-timedelta(minutes=1))
                    store.checkpoint(delivery, Result(state='published' if state == 'delivered' else 'unknown', error=XSS,
                                                     parts=[Part(tenant_slug=slug, delivery_id=delivery.id, kind='post', external_id='post-1',
                                                                 url='https://posts.test/post-1')]))
                ids[f'{slug}-{state}'] = sid
            with store.db:
                for verdict in ('allow', 'deny'):
                    store.db.execute('INSERT INTO guard_event VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                                     (uuid4().hex, utc_text(NOW), slug, org, f'{slug}-preview', ids[f'{slug}-awaiting'],
                                      'api', 'send', f'{slug}-attempt', verdict, json.dumps([XSS if verdict == 'deny' else 'ok'])))
                store.db.execute('INSERT INTO postiz_post VALUES(?,?,?,?,?)',
                                 (f'{slug}-preview', slug, ids[f'{slug}-awaiting'], config.channels[0].id, utc_text(NOW)))
                store.db.execute('INSERT INTO attempt VALUES(?,?,?,?,?,?,?,?,?)',
                                 (slug, ids[f'{slug}-awaiting'], config.channels[0].id, f'{slug}-attempt', f'{slug}-preview', 'send', 'sent', utc_text(NOW), utc_text(NOW)))
            store.event(slug, 'admin_test_event', slot_id=ids[f'{slug}-awaiting'], details={'text': XSS})
        store.bind_bot(BotBinding(bot_id='test-bot', token_ref='BOT_TOKEN', mode='webhook', secret_token_ref='BOT_SECRET', tenant_slugs=['demo', 'other']))
        with store.db:
            for slug in ('demo', 'other'):
                batch_id = f'{slug}-batch' if slug == 'demo' else FOREIGN[4]
                store.db.execute('''INSERT INTO bot_batch(batch_id,bot_id,tg_user_id,tenant_slug,member_id,state,opened_at,last_at,expires_at,claimed_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?)''', (batch_id, 'test-bot', 1, slug, ids[f'{slug}-member'], 'ready', utc_text(NOW), utc_text(NOW), utc_text(NOW+timedelta(hours=1)), utc_text(NOW)))
                for index, kind in enumerate(('media', 'text', 'voice', 'callback')):
                    store.db.execute('''INSERT INTO ingress_update(bot_id,update_id,tenant_slug,tg_user_id,kind,raw_ref,batch_id,ts,media_error)
                        VALUES(?,?,?,?,?,?,?,?,?)''', ('test-bot', index+(100 if slug == 'other' else 0), slug, 1, kind, 'NEVER-RENDER-RAW', batch_id, utc_text(NOW), XSS if index == 0 else None))
                store.db.execute('''INSERT INTO curator_job(id,tenant_slug,batch_key,input,input_hash,state,enqueued_at)
                    VALUES(?,?,?,?,?,?,?)''', (f'{slug}-job', slug, f'bot:{batch_id}', '{}', 'c'*64, 'queued', utc_text(NOW)))
                store.db.execute('''INSERT INTO curator_run(id,tenant_slug,job_id,run_no,worker,started_at,ended_at,outcome)
                    VALUES(?,?,?,?,?,?,?,?)''', (uuid4().hex, slug, f'{slug}-job', 1, 'test', utc_text(NOW), utc_text(NOW), 'ok'))
            store.db.execute('''INSERT INTO bot_batch(batch_id,bot_id,tg_user_id,state,opened_at,last_at,expires_at)
                VALUES(?,?,?,?,?,?,?)''', ('choosing-not-visible', 'test-bot', 1, 'choosing', utc_text(NOW), utc_text(NOW), utc_text(NOW+timedelta(hours=1))))
            store.db.execute('''INSERT INTO bot_outbox(id,bot_id,chat_id,dedupe_key,kind,text,state,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?)''', (uuid4().hex, 'test-bot', 1, 'seed', 'reply', 'private text', 'queued', utc_text(NOW), utc_text(NOW)))
    return ids


def snapshot(path: Path) -> dict[str, object]:
    with Store(path) as store:
        result = {table: store.db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
                  for table in ('event_log', 'approval', 'approval_nonce', 'asset', 'slot', 'attempt')}
        data = [tuple(row) for row in store.db.execute('SELECT id,data FROM asset ORDER BY id')]
        result['asset_checksum'] = hashlib.sha256(json.dumps(data).encode()).hexdigest()
        return result
