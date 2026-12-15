"""Pruebas de rendimiento DB/PostGIS, eliminación de N+1, pool y purga en worker (H33)."""
import os
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import event, text

from geocattle import db as database, worker
from geocattle.models import (
    Device, Event, Geofence, GeofenceSector, Maintenance,
    Notification, NotificationAttempt, Sector, utcnow,
)
from test_v3_api import v3
from test_v3_legacy_assignments import legacy_v3, register_device


EXPECTED_INDEXES = {
    'telemetry_farm_observed', 'telemetry_device_valid_gnss', 'mfa_factors_active_user',
    'notifications_pending_attempt', 'notifications_event_lookup', 'notifications_schedule_lookup',
    'auth_challenges_user_created', 'auth_challenges_session_lookup', 'login_sessions_user_lookup',
    'audit_log_session_lookup', 'events_active_animal', 'event_actions_event_lookup',
    'health_treatments_event_lookup', 'animal_measurements_holding_time', 'animal_reports_holding_time',
    'pasture_assignments_active_geofence', 'gateways_position_gist', 'request_metrics_occurred',
}


def _count_queries(db, fn):
    statements = []
    connection = db.connection()

    def capture(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    event.listen(connection, 'before_cursor_execute', capture)
    try:
        result = fn()
    finally:
        event.remove(connection, 'before_cursor_execute', capture)
    return result, len(statements)


@pytest.mark.skipif(not os.environ.get('TEST_DATABASE_URL'), reason='Requiere PostgreSQL/PostGIS de QA')
def test_notifications_geofences_and_maintenance_have_bounded_queries(legacy_v3):
    db, client, farm, owner = legacy_v3
    now = utcnow()
    polygon = 'POLYGON((0 0,1 0,1 1,0 1,0 0))'

    def seed_batch(count, prefix):
        for i in range(count):
            device_id = register_device(client)
            ev = Event(
                id=uuid4(), farm_id=farm.id, device_id=device_id, type='low_battery',
                severity='warning', condition='resolved', opened_at=now, resolved_at=now,
            )
            db.add(ev)
            db.flush()
            notice = Notification(
                id=uuid4(), event_id=ev.id, farm_id=farm.id, recipient_id=owner.id,
                channel='webhook', status='accepted', created_at=now, next_attempt_at=now,
            )
            db.add(notice)
            db.flush()
            db.add(NotificationAttempt(id=uuid4(), notification_id=notice.id, attempt=1, status='accepted'))
            db.add(NotificationAttempt(id=uuid4(), notification_id=notice.id, attempt=2, status='accepted'))
            sec = Sector(id=uuid4(), farm_id=farm.id, name=f'Sector {prefix}-{i}')
            db.add(sec)
            db.flush()
            fence = Geofence(
                id=uuid4(), farm_id=farm.id, sector_id=sec.id, name=f'Fence {prefix}-{i}',
                version=1, geometry=f'SRID=4326;{polygon}', active=True, created_at=now,
            )
            db.add(fence)
            db.flush()
            db.add(GeofenceSector(geofence_id=fence.id, sector_id=sec.id, farm_id=farm.id))
            db.add(Maintenance(
                id=uuid4(), farm_id=farm.id, device_id=device_id, kind='inspection',
                at=now, responsible_id=owner.id, result=f'Inspección {prefix}-{i}',
            ))
        db.commit()

    seed_batch(2, 'a')
    notices_small, q_notices_small = _count_queries(db, lambda: client.get('/api/v1/notifications'))
    fences_small, q_fences_small = _count_queries(db, lambda: client.get('/api/v1/geofences'))
    maint_small, q_maint_small = _count_queries(db, lambda: client.get('/api/v1/maintenance'))

    seed_batch(8, 'b')
    notices_large, q_notices_large = _count_queries(db, lambda: client.get('/api/v1/notifications'))
    fences_large, q_fences_large = _count_queries(db, lambda: client.get('/api/v1/geofences'))
    maint_large, q_maint_large = _count_queries(db, lambda: client.get('/api/v1/maintenance'))

    assert notices_small.status_code == 200 and notices_large.status_code == 200
    assert len(notices_large.json()['items']) == 10
    assert all(len(item['attempts']) == 2 for item in notices_large.json()['items'])
    assert fences_small.status_code == 200 and fences_large.status_code == 200
    assert len(fences_large.json()['items']) == 10
    assert all(item['geometry']['type'] == 'Polygon' and item['sector_ids'] for item in fences_large.json()['items'])
    assert maint_small.status_code == 200 and maint_large.status_code == 200
    assert len(maint_large.json()['items']) == 10
    assert all(item['device_name'] and item['responsible_name'] for item in maint_large.json()['items'])

    # El número de consultas debe ser O(1) constante, independiente de N (2 vs 10 filas).
    assert q_notices_large == q_notices_small
    assert q_fences_large == q_fences_small
    assert q_maint_large == q_maint_small


@pytest.mark.skipif(not os.environ.get('TEST_DATABASE_URL'), reason='Requiere PostgreSQL/PostGIS de QA')
def test_health_skips_synchronous_request_metrics_write(v3):
    owner = v3.client('owner')
    health = owner.get('/api/v1/health')
    assert health.status_code == 200
    health_req_id = health.headers['X-Request-ID']
    assert v3.db.execute(text('SELECT count(*) FROM request_metrics WHERE request_id=:r'), {'r': health_req_id}).scalar_one() == 0

    profile = owner.get('/api/v1/v3/profile')
    assert profile.status_code == 200
    profile_req_id = profile.headers['X-Request-ID']
    assert v3.db.execute(text('SELECT count(*) FROM request_metrics WHERE request_id=:r'), {'r': profile_req_id}).scalar_one() == 1


@pytest.mark.skipif(not os.environ.get('TEST_DATABASE_URL'), reason='Requiere PostgreSQL/PostGIS de QA')
def test_worker_purges_expired_sessions_challenges_and_tokens(v3):
    db = v3.db
    uid = v3.users['owner'].id
    now = utcnow()
    old = now - timedelta(days=2)
    recent = now - timedelta(minutes=2)
    future = now + timedelta(days=1)

    expired_sess = f'exp-{uuid4().hex}'
    revoked_sess = f'rev-{uuid4().hex}'
    audited_sess = f'aud-{uuid4().hex}'
    active_sess = f'act-{uuid4().hex}'
    for tok, exp, rev in [
        (expired_sess, old, None),
        (revoked_sess, future, old),
        (audited_sess, old, None),
        (active_sess, future, None),
    ]:
        db.execute(
            text('INSERT INTO login_sessions(token_hash,user_id,csrf_token,expires_at,revoked_at) VALUES(:t,:u,:c,:e,:r)'),
            {'t': tok, 'u': uid, 'c': 'csrf', 'e': exp, 'r': rev},
        )
    db.execute(
        text("INSERT INTO audit_log(id,farm_id,actor_id,object_type,object_id,action,at,session_token_hash) VALUES(:i,:f,:u,'session',:u,'qa',now(),:s)"),
        {'i': uuid4(), 'f': v3.farms['owner'].id, 'u': uid, 's': audited_sess},
    )

    old_chal = f'chal-old-{uuid4().hex}'
    consumed_chal = f'chal-con-{uuid4().hex}'
    recent_budget_chal = f'chal-bud-{uuid4().hex}'
    active_chal = f'chal-act-{uuid4().hex}'
    for tok, created, exp, cons in [
        (old_chal, old, old, None),
        (consumed_chal, old, future, old),
        (recent_budget_chal, recent, now - timedelta(minutes=1), None),
        (active_chal, now, future, None),
    ]:
        db.execute(
            text("INSERT INTO auth_challenges(id,user_id,token_hash,purpose,expires_at,consumed_at,created_at) VALUES(:i,:u,:t,'login',:e,:c,:cr)"),
            {'i': uuid4(), 'u': uid, 't': tok, 'e': exp, 'c': cons, 'cr': created},
        )

    old_tok = f'tok-old-{uuid4().hex}'
    consumed_tok = f'tok-con-{uuid4().hex}'
    active_tok = f'tok-act-{uuid4().hex}'
    for tok, exp, cons in [
        (old_tok, old, None),
        (consumed_tok, future, old),
        (active_tok, future, None),
    ]:
        db.execute(
            text("INSERT INTO account_tokens(id,user_id,purpose,token_hash,expires_at,consumed_at) VALUES(:i,:u,'reset_password',:t,:e,:c)"),
            {'i': uuid4(), 'u': uid, 't': tok, 'e': exp, 'c': cons},
        )
    db.commit()

    worker.cleanup_auth_state(db)

    sessions = set(db.scalars(text('SELECT token_hash FROM login_sessions WHERE user_id=:u'), {'u': uid}).all())
    assert active_sess in sessions and audited_sess in sessions
    assert expired_sess not in sessions and revoked_sess not in sessions

    challenges = set(db.scalars(text('SELECT token_hash FROM auth_challenges WHERE user_id=:u'), {'u': uid}).all())
    assert recent_budget_chal in challenges and active_chal in challenges
    assert old_chal not in challenges and consumed_chal not in challenges

    tokens = set(db.scalars(text('SELECT token_hash FROM account_tokens WHERE user_id=:u'), {'u': uid}).all())
    assert active_tok in tokens
    assert old_tok not in tokens and consumed_tok not in tokens


def test_db_engine_has_explicit_pool_limits_and_timeouts():
    assert database.engine.pool.size() == 10
    assert database.engine.pool._max_overflow == 10
    assert database.engine.pool._recycle == 1800
    if os.environ.get('TEST_DATABASE_URL'):
        with database.engine.connect() as conn:
            assert conn.execute(text('SHOW statement_timeout')).scalar_one() == '30s'


@pytest.mark.skipif(not os.environ.get('TEST_DATABASE_URL'), reason='Requiere PostgreSQL/PostGIS de QA')
def test_operational_indexes_migration_applied_and_idempotent(v3):
    applied = v3.db.scalar(text("SELECT 1 FROM schema_migrations WHERE version='020_operational_indexes.sql'"))
    assert applied == 1
    present = set(v3.db.scalars(text("SELECT indexname FROM pg_indexes WHERE schemaname='public'")).all())
    assert EXPECTED_INDEXES <= present


@pytest.mark.skipif(not os.environ.get('TEST_DATABASE_URL'), reason='Requiere PostgreSQL/PostGIS de QA')
def test_worker_process_outbox_has_bounded_queries(v3, monkeypatch):
    db, farm, now = v3.db, v3.farms['owner'], utcnow()
    monkeypatch.setattr(worker.settings(), 'notification_webhook_url', '')
    event_ids = []
    for i in range(6):
        dev = Device(
            id=uuid4(), farm_id=farm.id, hardware_id=f'outbox-hw-{uuid4().hex[:8]}',
            name=f'Outbox {i}', transport='academic', interval_seconds=300, installed_at=now,
        )
        db.add(dev)
        db.flush()
        ev = Event(
            id=uuid4(), farm_id=farm.id, device_id=dev.id, type='low_battery',
            severity='warning', condition='active', opened_at=now,
        )
        db.add(ev)
        db.flush()
        event_ids.append(ev.id)
        db.add(Notification(
            id=uuid4(), event_id=ev.id, farm_id=farm.id, channel='webhook',
            status='pending', created_at=now, next_attempt_at=now,
        ))
    db.flush()

    _, query_count = _count_queries(db, lambda: worker.process_outbox(db))
    assert query_count <= 4
    statuses = set(db.scalars(text('SELECT status FROM notifications WHERE event_id = ANY(:ids)'), {'ids': event_ids}).all())
    assert statuses == {'disabled'}
