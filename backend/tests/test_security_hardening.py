"""Pruebas de regresión de seguridad (H31, H32): alcance de predio, rate limits y encabezados."""
import json
import os
import secrets
from types import SimpleNamespace
from uuid import uuid4

import anyio
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from geocattle import main, v3_account
from geocattle.db import get_db
from geocattle.farm_access import NO_FARM
from geocattle.main import app
from geocattle.models import OwnerAccount, User
from geocattle.settings import settings
from test_v3_api import PASSWORD, PASSWORD_HASH, issue_enrol_invitation, v3


def _empty_owner(v3):
    """Crea un dueño sin predios asignados dentro de la transacción de prueba."""
    uid = uuid4()
    identity = User(
        id=uid, username=f'owner-empty-{uid}@qa.test', email=f'owner-empty-{uid}@qa.test',
        full_name='Dueño sin predio', password_hash=PASSWORD_HASH, role='owner', active=True,
    )
    v3.db.add(identity)
    v3.db.flush()
    v3.db.add(OwnerAccount(id=uuid4(), owner_user_id=uid, display_name='Cuenta sin predio', max_farms=1))
    v3.db.commit()
    v3.users['empty_owner'] = identity
    return v3.client('empty_owner')


@pytest.mark.skipif(not os.environ.get('TEST_DATABASE_URL'), reason='Requiere PostgreSQL/PostGIS V3 de prueba')
def test_legacy_audit_requires_active_farm_and_never_leaks_global_rows(v3):
    v3.db.execute(
        text(
            "INSERT INTO audit_log(id,farm_id,actor_id,object_type,object_id,action,at,after) "
            "VALUES(:id,NULL,:actor,'user',:ref,'global_secret_action',now(),'{\"secret\":\"no-filtrar\"}')"
        ),
        {'id': uuid4(), 'actor': v3.users['admin'].id, 'ref': str(uuid4())},
    )
    owner = _empty_owner(v3)
    response = owner.get('/api/v1/audit')
    assert response.status_code == 409, response.text
    assert response.json()['detail'] == NO_FARM


@pytest.mark.skipif(not os.environ.get('TEST_DATABASE_URL'), reason='Requiere PostgreSQL/PostGIS V3 de prueba')
def test_animal_and_sector_creation_require_active_farm_with_409_no_farm(v3):
    owner = _empty_owner(v3)
    animal = owner.post('/api/v1/animals', json={'diio': f'QA-{uuid4()}', 'name': 'Sin predio', 'orientation': 'milk'})
    assert animal.status_code == 409 and animal.json()['detail'] == NO_FARM
    sector = owner.post('/api/v1/sectors', json={'name': 'Sector sin predio'})
    assert sector.status_code == 409 and sector.json()['detail'] == NO_FARM


@pytest.mark.skipif(not os.environ.get('TEST_DATABASE_URL'), reason='Requiere PostgreSQL/PostGIS V3 de prueba')
def test_enrol_and_preview_validate_public_origin(v3):
    token = issue_enrol_invitation(v3, 'worker', f'origin-{uuid4().hex}@qa.test')
    headers = {'Origin': 'https://untrusted.invalid'}
    with TestClient(app, client=('198.51.100.10', 50000)) as visitor:
        assert visitor.post('/api/v1/v3/enrol/preview', json={'token': token}, headers=headers).status_code == 403
        res = visitor.post('/api/v1/v3/enrol', json={'token': token, 'password': PASSWORD, 'full_name': 'X'}, headers=headers)
        assert res.status_code == 403


@pytest.mark.skipif(not os.environ.get('TEST_DATABASE_URL'), reason='Requiere PostgreSQL/PostGIS V3 de prueba')
def test_enrol_rate_limits_password_brute_force_and_token_guessing(v3):
    token = issue_enrol_invitation(v3, 'veterinarian', v3.users['worker'].username, owner_key='other_owner')
    with TestClient(app, client=('198.51.100.11', 50000)) as attacker:
        for _ in range(10):
            assert attacker.post('/api/v1/v3/enrol', json={'token': token, 'password': 'wrong-password-123'}).status_code == 401
        assert attacker.post('/api/v1/v3/enrol', json={'token': token, 'password': PASSWORD}).status_code == 429

    with TestClient(app, client=('198.51.100.12', 50000)) as scanner:
        codes = [scanner.post('/api/v1/v3/enrol', json={'token': secrets.token_urlsafe(32), 'password': PASSWORD, 'full_name': 'X'}).status_code for _ in range(32)]
        assert 429 in codes


@pytest.mark.skipif(not os.environ.get('TEST_DATABASE_URL'), reason='Requiere PostgreSQL/PostGIS V3 de prueba')
def test_enrol_preview_and_password_reset_enforce_rate_limits(v3):
    with TestClient(app, client=('198.51.100.13', 50000)) as scanner:
        codes = [scanner.post('/api/v1/v3/enrol/preview', json={'token': secrets.token_urlsafe(32)}).status_code for _ in range(22)]
        assert 429 in codes

    with TestClient(app, client=('198.51.100.14', 50000)) as reset_scanner:
        codes = [reset_scanner.post('/api/v1/auth/password/reset', json={'token': secrets.token_urlsafe(32), 'new_password': 'new-strong-password-123'}).status_code for _ in range(22)]
        assert 429 in codes


def test_recovery_login_unknown_attempts_uses_lock_and_bounded_eviction(monkeypatch):
    assert hasattr(v3_account._unknown_attempts_lock, 'acquire')
    monkeypatch.setattr(v3_account, 'verify_password', lambda *_: False)
    monkeypatch.setattr(v3_account, '_public_origin', lambda _req: None)
    monkeypatch.setattr(settings(), 'allowed_origins', 'http://testserver')
    monkeypatch.setattr(v3_account._recovery_limiter, 'max_buckets', 5)
    v3_account._unknown_attempts.clear()
    clock = {'t': 1000.0}
    monkeypatch.setattr(v3_account._recovery_limiter, 'clock', lambda: clock['t'])

    db_stub = SimpleNamespace(scalar=lambda *_a, **_kw: None)
    for i in range(12):
        clock['t'] += 1.0
        with TestClient(app, client=('198.51.100.15', 50000)) as client:
            app.dependency_overrides[get_db] = lambda: db_stub
            try:
                res = client.post('/api/v1/auth/mfa/recovery-login', json={
                    'username': f'unknown-{i}@qa.test', 'password': 'wrong-password-123', 'recovery_code': '00000-00000-00000-00000',
                })
                assert res.status_code == 401
            finally:
                app.dependency_overrides.clear()
    assert len(v3_account._unknown_attempts) <= 5


@pytest.mark.parametrize('bad_length', [b'abc', b'-1', b'12, 12', b''])
def test_request_body_limit_returns_400_on_malformed_content_length(monkeypatch, bad_length):
    monkeypatch.setattr(main, 'persist_request_metrics', lambda *_: None)

    async def run_asgi():
        messages = []
        async def receive():
            return {'type': 'http.request', 'body': b'', 'more_body': False}
        async def send(msg):
            messages.append(msg)
        scope = {
            'type': 'http', 'method': 'POST', 'path': '/api/v1/auth/login', 'raw_path': b'/api/v1/auth/login',
            'query_string': b'', 'scheme': 'http', 'server': ('testserver', 80), 'client': ('127.0.0.1', 50000),
            'headers': [(b'host', b'testserver'), (b'content-length', bad_length)],
        }
        await app(scope, receive, send)
        return messages

    sent = anyio.run(run_asgi)
    assert sent[0]['status'] == 400 and 'Content-Length' in json.loads(sent[1]['body'])['detail']


def test_persist_request_metrics_ignores_malformed_content_length(monkeypatch):
    captured = {}
    class DummyTx:
        def __enter__(self): return self
        def __exit__(self, *args): return False
    monkeypatch.setattr('geocattle.db.SessionLocal', SimpleNamespace(begin=lambda: DummyTx()))
    monkeypatch.setattr('geocattle.v3_security.execute', lambda _db, _sql, **kw: captured.update(kw))
    req = SimpleNamespace(state=SimpleNamespace(actor=None, request_id='req-1'), method='POST', scope={}, headers={'content-length': 'bad'})
    main.persist_request_metrics(req, SimpleNamespace(status_code=400, headers={'content-length': 'bad'}), 1.5)
    assert captured['b'] == 0 and captured['o'] == 0


@pytest.mark.skipif(not os.environ.get('TEST_DATABASE_URL'), reason='Requiere PostgreSQL/PostGIS V3 de prueba')
def test_animals_search_escapes_ilike_wildcards(v3):
    owner = v3.client('owner')
    a1 = owner.post('/api/v1/animals', json={'diio': f'QA-{uuid4().hex[:6]}-100', 'name': 'Vaca 100%_especial', 'orientation': 'milk'})
    a2 = owner.post('/api/v1/animals', json={'diio': f'QA-{uuid4().hex[:6]}-200', 'name': 'Vaca Normal', 'orientation': 'milk'})
    assert a1.status_code == 201 and a2.status_code == 201
    special_id = a1.json()['id']

    for needle in ('%', '_'):
        res = owner.get('/api/v1/animals', params={'q': needle})
        assert res.status_code == 200 and res.json()['total'] == 1
        assert [item['id'] for item in res.json()['items']] == [special_id]
    assert owner.get('/api/v1/animals', params={'q': '%%%%'}).json()['total'] == 0
