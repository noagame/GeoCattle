"""Integración V3: roles, aislamiento, MFA y cambios atómicos sobre PostgreSQL.
Los datos y las métricas de cada prueba se revierten en una transacción externa.
"""
import json
import os
import secrets
from smtplib import SMTPServerDisconnected
from contextlib import ExitStack, contextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from geocattle.db import get_db
from geocattle.invitation_mail import process_invitation_mail
from geocattle.main import app
from geocattle.models import Animal, AnimalHolding, Farm, FarmMembership, OwnerAccount, RuleSettings, User, utcnow
from geocattle.security import hash_password, token_hash
from geocattle.settings import settings
from geocattle.v3_api import HEALTH_PRODUCT_POLICIES
from geocattle.v3_security import totp

pytestmark=pytest.mark.skipif(not os.environ.get('TEST_DATABASE_URL'),reason='Requiere PostgreSQL/PostGIS V3 de prueba')
PASSWORD='test-only-v3-strong-password'
PASSWORD_HASH=hash_password(PASSWORD)
VACCINE_TREATMENT = {
    'product_name': 'Producto ficticio QA', 'dose_value': 1, 'dose_unit': 'mL',
    'route': 'Subcutánea', 'product_registration': 'REG-QA', 'batch_number': 'LOTE-QA',
    'withdrawal_basis': 'Documento QA',
}


@pytest.fixture
def v3(monkeypatch):
    monkeypatch.setattr(settings(), 'admin_login_mfa', True)
    engine=create_engine(os.environ['TEST_DATABASE_URL'])
    with engine.connect() as conn:
        outer=conn.begin()
        db=Session(conn,join_transaction_mode='create_savepoint',expire_on_commit=False)
        now=utcnow()
        users={}
        for name,role in [('admin','admin'),('owner','owner'),('other_owner','owner'),('worker','worker'),('vet','veterinarian'),('viewer','viewer')]:
            uid=uuid4()
            users[name]=User(id=uid,username=f'{name}-{uid}@qa.test',email=f'{name}-{uid}@qa.test',full_name='QA '+name,password_hash=PASSWORD_HASH,role=role,active=True)
        db.add_all(users.values());db.flush()
        farms={}
        for key in ('owner','other_owner'):
            account=OwnerAccount(id=uuid4(),owner_user_id=users[key].id,display_name='QA '+key,max_farms=3)
            db.add(account);db.flush()
            farm=Farm(id=uuid4(),account_id=account.id,name='QA predio '+key,environment=settings().app_env)
            db.add(farm);db.flush();db.add(RuleSettings(farm_id=farm.id))
            users[key].farm_id=farm.id
            farms[key]=farm
        members={}
        for key in ('worker','vet','viewer'):
            user=users[key];user.farm_id=farms['owner'].id
            membership=FarmMembership(id=uuid4(),farm_id=farms['owner'].id,user_id=user.id,role_code=user.role,granted_by=users['owner'].id,valid_from=now-timedelta(days=1))
            db.add(membership);members[key]=membership
        animals={}
        for key in ('owner','other_owner'):
            animal=Animal(id=uuid4(),farm_id=farms[key].id,diio=f'QA-{uuid4()}',name='QA bovino '+key,orientation='milk',production_type='milk')
            db.add(animal);db.flush()
            db.add(AnimalHolding(id=uuid4(),farm_id=farms[key].id,animal_id=animal.id,valid_from=now-timedelta(days=10),reason='QA fixture'))
            animals[key]=animal
        db.commit()
        def override():
            try:
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise
        @contextmanager
        def metrics_transaction():
            with db.begin_nested():
                yield db
        monkeypatch.setattr('geocattle.db.SessionLocal',SimpleNamespace(begin=metrics_transaction))
        app.dependency_overrides[get_db]=override
        clock={'value':1800000010}
        monkeypatch.setattr('geocattle.v3_security.time.time',lambda:clock['value'])
        with ExitStack() as stack:
            def client_for(key,login=True):
                client=stack.enter_context(TestClient(app))
                if login:
                    response=client.post('/api/v1/auth/login',json={'username':users[key].username,'password':PASSWORD})
                    assert response.status_code==200,response.text
                    if key!='admin':client.headers['X-CSRF-Token']=response.json()['csrf_token']
                return client
            yield SimpleNamespace(db=db,users=users,farms=farms,members=members,animals=animals,client=client_for,clock=clock)
        app.dependency_overrides.clear();db.close();outer.rollback()
    engine.dispose()


def test_admin_password_session_opens_panel_and_respects_mfa_policy(v3, monkeypatch):
    config = settings()
    monkeypatch.setattr(config, 'admin_login_mfa', False)
    client = v3.client('admin', login=False)
    username = v3.users['admin'].username
    assert client.get('/api/v1/v3/admin/kpis').status_code == 401
    assert client.post('/api/v1/auth/login', json={'username': username, 'password': 'incorrecta'}).status_code == 401
    login = client.post('/api/v1/auth/login', json={'username': username, 'password': PASSWORD})
    assert login.status_code == 200, login.text
    assert 'mfa_required' not in login.json()
    assert login.json()['user']['role'] == 'admin'
    assert client.get('/api/v1/v3/admin/kpis').status_code == 200
    monkeypatch.setattr(config, 'admin_login_mfa', True)
    assert client.get('/api/v1/v3/admin/kpis').status_code == 401
    challenge = client.post('/api/v1/auth/login', json={'username': username, 'password': PASSWORD})
    assert challenge.status_code == 200, challenge.text
    assert challenge.json()['mfa_required'] is True


def body(v3,action,payload,version=None):
    return {'action':action,'animal_id':str(v3.animals['owner'].id),
      'expected_version':version if version is not None else v3.animals['owner'].version,
      'payload':payload,'idempotency_key':str(uuid4())}


def enable_owner_mfa(v3,client):
    setup=client.post('/api/v1/auth/mfa/setup',json={'password':PASSWORD})
    assert setup.status_code==200,setup.text
    response=client.post('/api/v1/auth/mfa/verify',json={'challenge_token':setup.json()['challenge_token'],'code':totp(setup.json()['secret'])})
    assert response.status_code==200,response.text
    client.headers['X-CSRF-Token']=response.json()['csrf_token']
    return setup.json()['secret']


def operation_write(v3,client,secret,method,path,payload=None):
    v3.clock['value']+=30
    authorized=client.post('/api/v1/auth/operation',json={'password':PASSWORD,'code':totp(secret),'method':method,'path':path,'payload':payload or {}})
    assert authorized.status_code==200,authorized.text
    return client.request(method,path,json=payload,headers={'X-Operation-Token':authorized.json()['operation_token']})


def test_admin_requires_real_totp_enrollment_login_and_one_use_challenge(v3):
    client=v3.client('admin',login=False)
    challenge=client.post('/api/v1/auth/login',json={'username':v3.users['admin'].username,'password':PASSWORD})
    assert challenge.status_code==200,challenge.text
    assert challenge.json()['mfa_required'] and challenge.json()['setup_required']
    assert 'geocattle_session' not in client.cookies
    assert client.get('/api/v1/v3/admin/kpis').status_code==401
    secret=challenge.json()['secret']
    token=challenge.json()['challenge_token']
    verified=client.post('/api/v1/auth/mfa/verify',json={'challenge_token':token,'code':totp(secret)})
    assert verified.status_code==200,verified.text
    assert verified.json()['user']['role']=='admin'
    assert verified.json()['user']['mfa_enabled'] is True
    client.headers['X-CSRF-Token']=verified.json()['csrf_token']
    kpis=client.get('/api/v1/v3/admin/kpis')
    assert kpis.status_code==200,kpis.text
    assert kpis.json()['instance_resources']['database_bytes']>0
    assert kpis.json()['usage_24h']['request_bytes']>=0
    assert client.post('/api/v1/auth/mfa/verify',json={'challenge_token':token,'code':totp(secret)}).status_code==401
    factor=v3.db.execute(text('SELECT protected_data FROM mfa_factors WHERE user_id=:u'),{'u':v3.users['admin'].id}).scalar_one()
    assert secret.encode() not in bytes(factor)
    assert v3.db.execute(text('SELECT token_hash FROM auth_challenges WHERE token_hash=:t'),{'t':token_hash(token)}).scalar_one()==token_hash(token)
    assert client.post('/api/v1/auth/logout').status_code==204
    assert client.get('/api/v1/v3/admin/kpis').status_code==401
    v3.clock['value']+=30
    login=client.post('/api/v1/auth/login',json={'username':v3.users['admin'].username,'password':PASSWORD})
    assert login.status_code==200 and login.json()['setup_required'] is False
    assert 'secret' not in login.json()
    response=client.post('/api/v1/auth/mfa/verify',json={'challenge_token':login.json()['challenge_token'],'code':totp(secret)})
    assert response.status_code==200,response.text
    assert client.get('/api/v1/v3/admin/kpis').status_code==200


def test_owner_is_denied_other_owner_farm_animal_and_context(v3):
    client=v3.client('owner')
    foreign_animal=v3.animals['other_owner'].id
    assert client.get(f'/api/v1/animals/{foreign_animal}').status_code==403
    assert client.get(f'/api/v1/v3/animals/{foreign_animal}/record').status_code==403
    assert client.post('/api/v1/auth/context',json={'farm_id':str(v3.farms['other_owner'].id)}).status_code==403
    assert client.patch(f"/api/v1/v3/farms/{v3.farms['other_owner'].id}",json={'name':'Intento ajeno'}).status_code==403
    owned=client.get('/api/v1/v3/farms')
    assert owned.status_code==200
    assert {item['id'] for item in owned.json()['items']}=={str(v3.farms['owner'].id)}


def test_worker_pending_health_does_not_mutate_until_owner_approval(v3):
    worker=v3.client('worker');owner=v3.client('owner')
    other_owner=v3.client('other_owner');vet=v3.client('vet')
    counts='/api/v1/v3/activity-counts'
    payload={'event_type':'vaccination','description':'Vacuna aplicada y reportada por trabajador',
             'treatments':[VACCINE_TREATMENT]}
    submitted=worker.post('/api/v1/v3/changes',json=body(v3,'health_record',payload))
    assert submitted.status_code==201,submitted.text
    assert submitted.json()['status']=='pending'
    req=submitted.json()['id']
    detail=f'/api/v1/v3/changes/{req}'
    assert worker.get(detail).json()['status']=='pending'
    assert owner.get(detail).json()['id']==req
    assert other_owner.get(detail).status_code==404
    assert vet.get(detail).status_code==404
    assert owner.get(counts).json()['pending_changes']==1
    assert other_owner.get(counts).json()['pending_changes']==0
    notice=owner.get('/api/v1/v3/notifications').json()['items'][0]
    assert notice['request_id']==req and owner.get(counts).json()['unread_notices']==1
    assert worker.post(f"/api/v1/v3/notifications/{notice['id']}/read",json={}).status_code==403
    assert owner.post(f"/api/v1/v3/notifications/{notice['id']}/read",json={}).status_code==200
    assert owner.get(counts).json()['unread_notices']==0
    before=owner.get(f"/api/v1/v3/animals/{v3.animals['owner'].id}/record")
    assert before.status_code==200 and before.json()['health_events']==[]
    assert before.json()['pending_health_warning'] is True
    assert len(before.json()['pending'])==1
    approved=owner.post(f'/api/v1/v3/changes/{req}/decision',json={'decision':'approved'})
    assert approved.status_code==200,approved.text
    assert approved.json()['status']=='applied'
    assert worker.get(detail).json()['status']=='applied'
    assert worker.get(counts).json()['unread_notices']==1
    assert owner.get(counts).json()['pending_changes']==0
    after=owner.get(f"/api/v1/v3/animals/{v3.animals['owner'].id}/record")
    assert after.status_code==200
    assert len(after.json()['health_events'])==1 and after.json()['health_events'][0]['effective'] is True
    assert after.json()['health_events'][0]['treatments'][0]['batch_number'] == 'LOTE-QA'
    assert after.json()['pending_health_warning'] is False
    assert v3.animals['owner'].version==2
    repeat=owner.post(f'/api/v1/v3/changes/{req}/decision',json={'decision':'approved'})
    assert repeat.status_code==200,repeat.text
    assert v3.db.execute(text('SELECT count(*) FROM health_events WHERE request_id=CAST(:r AS uuid)'),{'r':req}).scalar_one()==1


def test_clinical_workflow_with_read_insert_only_history(v3):
    if not v3.db.scalar(text('SELECT rolsuper FROM pg_roles WHERE rolname=current_user')):
        pytest.skip('La base QA requiere un administrador para crear el rol temporal de la aplicación')
    role=f'qa_clinical_{uuid4().hex}'
    v3.db.execute(text(f'CREATE ROLE {role} NOLOGIN'))
    v3.db.execute(text(f'GRANT USAGE ON SCHEMA public TO {role}'))
    v3.db.execute(text(f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {role}'))
    v3.db.execute(text('REVOKE UPDATE, DELETE ON change_requests, change_decisions, change_applications, '
                        f'animal_measurements, health_events, health_schedules FROM {role}'))
    v3.db.execute(text(f'SET LOCAL ROLE {role}'))
    v3.db.commit()
    assert not v3.db.scalar(text("SELECT has_table_privilege('change_requests', 'UPDATE')"))

    vet=v3.client('vet')
    profile={'breed':'Ankole-Watusi','color':'Cafe','sex':'female','birth_date':'2024-04-16',
             'weight_kg':750,'height_cm':240}
    change=body(v3,'animal_profile',profile)
    saved=vet.post('/api/v1/v3/changes',json=change)
    assert saved.status_code==201,saved.text
    assert saved.json()['decision']=='direct'
    repeated=vet.post('/api/v1/v3/changes',json=change)
    assert repeated.status_code==201,repeated.text
    assert repeated.json()=={'id':saved.json()['id'],'status':'applied'}

    worker=v3.client('worker')
    owner=v3.client('owner')
    observation={'event_type':'observation','description':'Control de integración QA'}
    pending=worker.post('/api/v1/v3/changes',json=body(v3,'health_record',observation))
    assert pending.status_code==201 and pending.json()['status']=='pending',pending.text
    decision=f"/api/v1/v3/changes/{pending.json()['id']}/decision"
    approved=owner.post(decision,json={'decision':'approved'})
    assert approved.status_code==200,approved.text
    assert owner.post(decision,json={'decision':'approved'}).status_code==200

    corrected=vet.post('/api/v1/v3/changes',json=body(v3,'health_record',{
        **observation,'operation':'correct','target_event_id':approved.json()['entity_id']}))
    assert corrected.status_code==201,corrected.text
    record=vet.get(f"/api/v1/v3/animals/{v3.animals['owner'].id}/record")
    assert record.status_code==200,record.text
    result=record.json()
    assert {key:result['animal'][key] for key in ('breed','color','sex','birth_date')} == {
        key:profile[key] for key in ('breed','color','sex','birth_date')}
    measured=result['measurements']
    assert len(measured)==1 and measured[0]['weight_kg']==750 and measured[0]['height_cm']==240
    assert len(result['health_events'])==2 and sum(event['effective'] for event in result['health_events'])==1


def test_veterinarian_direct_health_and_correction_preserve_history(v3):
    vet=v3.client('vet')
    first=vet.post('/api/v1/v3/changes',json=body(v3,'health_record',{'event_type':'pathology','description':'Evaluación clínica','diagnosis':'Hallazgo de prueba'}))
    assert first.status_code==201,first.text
    assert first.json()['status']=='applied' and first.json()['decision']=='direct'
    original=first.json()['entity_id']
    corrected=vet.post('/api/v1/v3/changes',json=body(v3,'health_record',{'event_type':'pathology','operation':'correct','target_event_id':original,'description':'Corrección clínica','diagnosis':'Hallazgo corregido'}))
    assert corrected.status_code==201,corrected.text
    record=vet.get(f"/api/v1/v3/animals/{v3.animals['owner'].id}/record")
    assert record.status_code==200,record.text
    assert len(record.json()['health_events'])==2
    assert sum(item['effective'] for item in record.json()['health_events'])==1
    decisions=v3.db.execute(text("SELECT decision,decided_by FROM change_decisions d JOIN change_requests r ON r.id=d.request_id WHERE r.requested_by=:u"),{'u':v3.users['vet'].id}).all()
    assert len(decisions)==2 and all(d.decision=='direct' and d.decided_by==v3.users['vet'].id for d in decisions)


def test_worker_trust_is_action_specific_and_revocable(v3):
    worker=v3.client('worker');owner=v3.client('owner')
    pending=worker.post('/api/v1/v3/changes',json=body(v3,'animal_report',{'description':'Reporte sujeto a revisión'}))
    assert pending.status_code==201 and pending.json()['status']=='pending'
    assert v3.db.execute(text('SELECT count(*) FROM animal_reports')).scalar_one()==0
    grant_body={'membership_id':str(v3.members['worker'].id),'action':'animal_report'}
    assert owner.post('/api/v1/v3/trust',json=grant_body).status_code==403
    secret=enable_owner_mfa(v3,owner)
    grant=operation_write(v3,owner,secret,'POST','/api/v1/v3/trust',grant_body)
    assert grant.status_code==201,grant.text
    direct=worker.post('/api/v1/v3/changes',json=body(v3,'animal_report',{'description':'Reporte con confianza vigente'}))
    assert direct.status_code==201,direct.text
    assert direct.json()['status']=='applied' and direct.json()['decision']=='direct'
    decision=v3.db.execute(text('SELECT trust_grant_id FROM change_decisions WHERE request_id=CAST(:r AS uuid)'),{'r':direct.json()['id']}).scalar_one()
    assert str(decision)==grant.json()['id']
    different=worker.post('/api/v1/v3/changes',json=body(v3,'animal_status',{'status':'missing'}))
    assert different.status_code==201 and different.json()['status']=='pending'
    assert v3.animals['owner'].status=='active'
    # El rollback externo fija now() para todas las peticiones de QA;
    # antedatar la concesión evita un intervalo de longitud cero artificial.
    v3.db.execute(text("UPDATE trust_grants SET valid_from=valid_from-interval '1 second' WHERE id=CAST(:i AS uuid)"),{'i':grant.json()['id']})
    assert operation_write(v3,owner,secret,'DELETE',f"/api/v1/v3/trust/{grant.json()['id']}").status_code==204
    revoked=worker.post('/api/v1/v3/changes',json=body(v3,'animal_report',{'description':'Reporte después de revocación'}))
    assert revoked.status_code==201 and revoked.json()['status']=='pending'


def test_legacy_viewer_can_read_but_cannot_write_or_review(v3):
    viewer=v3.client('viewer')
    assert viewer.get('/api/v1/animals').status_code==200
    assert viewer.get(f"/api/v1/v3/animals/{v3.animals['owner'].id}/record").status_code==200
    assert viewer.post('/api/v1/v3/changes',json=body(v3,'animal_status',{'status':'missing'})).status_code==403
    assert viewer.patch(f"/api/v1/animals/{v3.animals['owner'].id}",json={'name':'Sin permiso'}).status_code==403
    assert viewer.post('/api/v1/sectors',json={'name':'No autorizado'}).status_code==403
    assert viewer.get('/api/v1/v3/admin/users').status_code==403
    assert viewer.get('/api/v1/v3/audit').status_code==403


def test_owner_approval_detects_changed_animal_version_and_keeps_pending(v3):
    worker=v3.client('worker');vet=v3.client('vet');owner=v3.client('owner')
    proposal=worker.post('/api/v1/v3/changes',json=body(v3,'animal_status',{'status':'missing'},version=1))
    assert proposal.status_code==201,proposal.text
    direct=vet.post('/api/v1/v3/changes',json=body(v3,'animal_profile',{'color':'Marrón'},version=1))
    assert direct.status_code==201,direct.text
    assert v3.animals['owner'].version==2
    conflict=owner.post(f"/api/v1/v3/changes/{proposal.json()['id']}/decision",json={'decision':'approved'})
    assert conflict.status_code==409,conflict.text
    assert v3.animals['owner'].status=='active' and v3.animals['owner'].color=='Marrón'
    assert v3.db.execute(text('SELECT count(*) FROM change_decisions WHERE request_id=CAST(:r AS uuid)'),{'r':proposal.json()['id']}).scalar_one()==0
    pending=owner.get('/api/v1/v3/changes')
    assert pending.status_code==200
    assert next(item for item in pending.json()['items'] if item['id']==proposal.json()['id'])['status']=='pending'
    rejected=owner.post(f"/api/v1/v3/changes/{proposal.json()['id']}/decision",json={'decision':'rejected','reason':'Se reformulará con los datos actuales'})
    assert rejected.status_code==200,rejected.text


def test_legacy_reconciliation_never_resurrects_a_revoked_membership(v3):
    from geocattle.seed_v3 import reconcile_legacy
    member=v3.members['worker']
    member.valid_to=utcnow()-timedelta(hours=1)
    v3.db.flush()
    reconcile_legacy(v3.db)
    count=v3.db.execute(text('SELECT count(*) FROM farm_memberships WHERE user_id=:u AND farm_id=:f'),{'u':v3.users['worker'].id,'f':v3.farms['owner'].id}).scalar_one()
    active=v3.db.execute(text("SELECT count(*) FROM farm_memberships WHERE user_id=:u AND farm_id=:f AND now() <@ tstzrange(valid_from,valid_to,'[)')"),{'u':v3.users['worker'].id,'f':v3.farms['owner'].id}).scalar_one()
    assert count==1 and active==0


def test_worker_health_trust_never_authorizes_editing_veterinary_diagnosis(v3):
    vet=v3.client('vet');worker=v3.client('worker');owner=v3.client('owner')
    original=vet.post('/api/v1/v3/changes',json=body(v3,'health_record',{'event_type':'diagnosis','description':'Diagnóstico registrado por veterinario','diagnosis':'Hallazgo clínico'}))
    assert original.status_code==201,original.text
    event=original.json()['entity_id']
    secret=enable_owner_mfa(v3,owner)
    trust=operation_write(v3,owner,secret,'POST','/api/v1/v3/trust',{'membership_id':str(v3.members['worker'].id),'action':'health_record'})
    assert trust.status_code==201,trust.text
    for operation in ('correct','void'):
        forged=worker.post('/api/v1/v3/changes',json=body(v3,'health_record',{'event_type':'vaccination','operation':operation,'target_event_id':event,'description':'Intento de sustituir diagnóstico con un tipo permitido'}))
        assert forged.status_code==403,forged.text
    record=vet.get(f"/api/v1/v3/animals/{v3.animals['owner'].id}/record")
    assert record.status_code==200,record.text
    assert len(record.json()['health_events'])==1
    assert record.json()['health_events'][0]['id']==event
    assert record.json()['health_events'][0]['effective'] is True


def test_mfa_failure_budget_survives_new_challenges_for_same_identity(v3):
    client=v3.client('admin',login=False)
    credentials={'username':v3.users['admin'].username,'password':PASSWORD}
    challenge_a=client.post('/api/v1/auth/login',json=credentials)
    challenge_b=client.post('/api/v1/auth/login',json=credentials)
    assert challenge_a.status_code==200 and challenge_b.status_code==200
    counter=v3.clock['value']//30
    valid={totp(challenge_b.json()['secret'],counter+delta) for delta in (-1,0,1)}
    invalid=next(str(number).zfill(6) for number in range(1000000) if str(number).zfill(6) not in valid)
    # Rotar el token no reinicia el presupuesto global de la misma identidad.
    for token in [challenge_a.json()['challenge_token']]*3+[challenge_b.json()['challenge_token']]*2:
        failed=client.post('/api/v1/auth/mfa/verify',json={'challenge_token':token,'code':invalid})
        assert failed.status_code==401,failed.text
    attempts=v3.db.execute(text("SELECT sum(attempts) FROM auth_challenges WHERE user_id=:u AND verified_at IS NULL"),{'u':v3.users['admin'].id}).scalar_one()
    assert attempts==5
    blocked=client.post('/api/v1/auth/mfa/verify',json={'challenge_token':challenge_b.json()['challenge_token'],'code':totp(challenge_b.json()['secret'])})
    assert blocked.status_code==429,blocked.text
    challenge_c=client.post('/api/v1/auth/login',json=credentials)
    assert challenge_c.status_code==429,challenge_c.text
    assert 'geocattle_session' not in client.cookies
    assert client.get('/api/v1/v3/admin/kpis').status_code==401


def test_owner_without_farm_gets_actionable_dashboard_conflict(v3):
    uid=uuid4()
    identity=User(id=uid,username=f'owner-empty-{uid}@qa.test',email=f'owner-empty-{uid}@qa.test',full_name='Dueño sin predio',password_hash=PASSWORD_HASH,role='owner',active=True)
    v3.db.add(identity);v3.db.flush()
    v3.db.add(OwnerAccount(id=uuid4(),owner_user_id=uid,display_name='Cuenta nueva',max_farms=1));v3.db.commit()
    v3.users['empty_owner']=identity
    owner=v3.client('empty_owner')
    response=owner.get('/api/v1/dashboard')
    assert response.status_code==409,response.text
    farms=owner.get('/api/v1/v3/farms')
    assert farms.status_code==200 and farms.json()['items']==[]
    assert owner.get('/api/v1/auth/me').json()['user']['farm_id'] is None


def test_owner_can_list_and_reactivate_owned_inactive_farm_only(v3):
    owner=v3.client('owner');foreign=v3.client('other_owner')
    ident=str(v3.farms['owner'].id)
    disabled=owner.patch(f'/api/v1/v3/farms/{ident}',json={'active':False})
    assert disabled.status_code==200 and disabled.json()['active'] is False,disabled.text
    listing=owner.get('/api/v1/v3/farms')
    assert listing.status_code==200,listing.text
    assert [(item['id'],item['active']) for item in listing.json()['items']]==[(ident,False)]
    assert owner.get('/api/v1/dashboard').status_code==409
    denied=foreign.patch(f'/api/v1/v3/farms/{ident}',json={'active':True})
    assert denied.status_code==403,denied.text
    restored=owner.patch(f'/api/v1/v3/farms/{ident}',json={'active':True})
    assert restored.status_code==200 and restored.json()['active'] is True,restored.text
    assert owner.get('/api/v1/dashboard').status_code==200
    me=owner.get('/api/v1/auth/me')
    assert me.status_code==200 and me.json()['user']['farm_id']==ident


def test_owner_can_manage_inactive_farm_without_using_it_as_context(v3):
    client=v3.client('owner');farm=v3.farms['owner']
    disabled=client.patch(f'/api/v1/v3/farms/{farm.id}',json={'active':False})
    assert disabled.status_code==200,disabled.text
    listed=client.get('/api/v1/v3/farms')
    assert listed.status_code==200
    assert any(item['id']==str(farm.id) and not item['active'] for item in listed.json()['items'])
    assert client.get('/api/v1/dashboard').status_code==409
    enabled=client.patch(f'/api/v1/v3/farms/{farm.id}',json={'active':True})
    assert enabled.status_code==200,enabled.text
    assert client.get('/api/v1/dashboard').status_code==200


@pytest.mark.parametrize('profile', ['worker', 'vet', 'viewer'])
def test_collaborator_read_views_and_owner_only_actions_are_separated(v3, profile):
    client = v3.client(profile)
    for path in ('/api/v1/dashboard', '/api/v1/animals', '/api/v1/geofences',
                 '/api/v1/events', '/api/v1/v3/gateways'):
        response = client.get(path)
        assert response.status_code == 200, (profile, path, response.text)
    for path in ('/api/v1/v3/admin/users', '/api/v1/v3/admin/owners',
                 '/api/v1/v3/audit', '/api/v1/v3/memberships',
                 '/api/v1/v3/invitations', '/api/v1/v3/trust',
                 '/api/v1/hardware/receiver'):
        response = client.get(path)
        assert response.status_code == 403, (profile, path, response.text)
    foreign = v3.animals['other_owner'].id
    assert client.get(f'/api/v1/animals/{foreign}').status_code == 403
    assert client.get(f'/api/v1/v3/animals/{foreign}/record').status_code == 403
    assert client.post('/api/v1/auth/context', json={'farm_id': str(v3.farms['other_owner'].id)}).status_code == 403


def test_worker_can_propose_own_health_correction_but_not_veterinary_report(v3):
    worker = v3.client('worker')
    owner = v3.client('owner')
    vet = v3.client('vet')
    submitted = worker.post('/api/v1/v3/changes', json=body(v3, 'health_record', {
        'event_type': 'vaccination', 'description': 'Reporte propio de vacuna administrada',
        'treatments': [VACCINE_TREATMENT]}))
    assert submitted.status_code == 201 and submitted.json()['status'] == 'pending'
    approved = owner.post(f"/api/v1/v3/changes/{submitted.json()['id']}/decision", json={'decision': 'approved'})
    assert approved.status_code == 200, approved.text
    own_event = approved.json()['entity_id']
    record = worker.get(f"/api/v1/v3/animals/{v3.animals['owner'].id}/record")
    assert record.status_code == 200, record.text
    own = next(event for event in record.json()['health_events'] if event['id'] == own_event)
    assert own['recorded_by'] == str(v3.users['worker'].id)
    correction = worker.post('/api/v1/v3/changes', json=body(v3, 'health_record', {
        'event_type': 'vaccination', 'operation': 'correct', 'target_event_id': own_event,
        'description': 'Corrección de mi propio reporte', 'treatments': [VACCINE_TREATMENT]}))
    assert correction.status_code == 201 and correction.json()['status'] == 'pending', correction.text
    veterinary = vet.post('/api/v1/v3/changes', json=body(v3, 'health_record', {
        'event_type': 'vaccination', 'description': 'Vacunación registrada por veterinario',
        'treatments': [VACCINE_TREATMENT]}))
    assert veterinary.status_code == 201 and veterinary.json()['status'] == 'applied'
    for operation in ('correct', 'void'):
        denied = worker.post('/api/v1/v3/changes', json=body(v3, 'health_record', {
            'event_type': 'vaccination', 'operation': operation,
            'target_event_id': veterinary.json()['entity_id'], 'description': 'Intento sobre reporte ajeno'}))
        assert denied.status_code == 403, denied.text


@pytest.mark.parametrize('role', ['vet', 'worker'])
def test_vaccination_requires_a_named_product(v3, role):
    client = v3.client(role)
    path = '/api/v1/v3/changes'
    vaccination = {'event_type': 'vaccination', 'description': 'Vacuna de QA'}
    assert client.post(path, json=body(v3, 'health_record', vaccination)).status_code == 422
    vaccination['treatments'] = [{**VACCINE_TREATMENT, 'product_name': '   '}]
    assert client.post(path, json=body(v3, 'health_record', vaccination)).status_code == 422
    assert client.get(path).json()['total'] == 0


@pytest.mark.parametrize(('kind', 'route'), [('vaccination', 'Intramamaria'), ('vaccination', 'Oral'), ('antibiotic', 'Intranasal')])
def test_health_event_uses_its_own_product_routes(v3, kind, route):
    vet = v3.client('vet')
    policy = vet.get('/api/v1/v3/health/product-policies').json()
    assert policy[kind]['required']
    assert route not in policy[kind]['routes']
    event = {'event_type': kind, 'description': 'Administración QA'}
    path = '/api/v1/v3/changes'
    assert vet.post(path, json=body(v3, 'health_record', event)).status_code == 422
    event['treatments'] = [{**VACCINE_TREATMENT, 'route': route}]
    assert vet.post(path, json=body(v3, 'health_record', event)).status_code == 422
    valid_route = 'Oral' if kind == 'antibiotic' else 'Subcutánea'
    assert valid_route in policy[kind]['routes']
    event['treatments'] = [{**VACCINE_TREATMENT, 'route': valid_route}]
    assert vet.post(path, json=body(v3, 'health_record', event)).status_code == 201


@pytest.mark.parametrize('kind', ['examination', 'pathology', 'diagnosis', 'injury', 'death', 'observation'])
def test_health_events_without_products_reject_treatments(v3, kind):
    vet = v3.client('vet')
    event = {'event_type': kind, 'description': 'Registro QA'}
    path = '/api/v1/v3/changes'
    assert vet.post(path, json=body(v3, 'health_record', {**event, 'treatments': [VACCINE_TREATMENT]})).status_code == 422
    assert vet.post(path, json=body(v3, 'health_record', event)).status_code == 201


def test_procedure_allows_optional_product_but_void_rejects_it(v3):
    vet = v3.client('vet')
    event = {'event_type': 'procedure', 'description': 'Procedimiento QA'}
    path = '/api/v1/v3/changes'
    assert vet.post(path, json=body(v3, 'health_record', event)).status_code == 201
    treatment = {**VACCINE_TREATMENT, 'route': 'Tópica'}
    result = vet.post(path, json=body(v3, 'health_record', {**event, 'treatments': [treatment]}))
    assert result.status_code == 201, result.text
    voided = {**event, 'operation': 'void', 'target_event_id': result.json()['entity_id']}
    assert vet.post(path, json=body(v3, 'health_record', {**voided, 'treatments': [treatment]})).status_code == 422
    assert vet.post(path, json=body(v3, 'health_record', voided)).status_code == 201


@pytest.mark.parametrize(('route', 'correction_status'), [('S.C.', 201), ('Oral', 422)])
def test_correction_checks_historical_route_of_the_same_product(v3, monkeypatch, route, correction_status):
    vet = v3.client('vet')
    path = '/api/v1/v3/changes'
    event = {'event_type': 'vaccination', 'description': 'Vacunación QA', 'treatments': [VACCINE_TREATMENT]}
    historical = {**VACCINE_TREATMENT, 'route': route}
    vaccine_policy = HEALTH_PRODUCT_POLICIES['vaccination']
    with monkeypatch.context() as old_policy:
        old_policy.setitem(vaccine_policy, 'routes', (*vaccine_policy['routes'], historical['route']))
        result = vet.post(path, json=body(v3, 'health_record', {**event, 'treatments': [historical]}))
    assert result.status_code == 201, result.text
    original = result.json()['entity_id']

    correction = {**event, 'operation': 'correct', 'target_event_id': original, 'description': 'Corrección QA'}
    changed_name = {**historical, 'product_name': 'Otro producto'}
    assert vet.post(path, json=body(v3, 'health_record', {**correction, 'treatments': [changed_name]})).status_code == 422
    result = vet.post(path, json=body(v3, 'health_record', {**correction, 'treatments': [historical]}))
    assert result.status_code == correction_status, result.text
    if correction_status == 422:
        corrected = vet.post(path, json=body(v3, 'health_record', {**correction, 'treatments': [VACCINE_TREATMENT]}))
        assert corrected.status_code == 201, corrected.text
    record = vet.get(f"/api/v1/v3/animals/{v3.animals['owner'].id}/record").json()
    assert sorted(t['route'] for t in record['treatments']) == sorted([route, route if correction_status == 201 else VACCINE_TREATMENT['route']])


def test_health_record_returns_all_products_of_listed_events(v3):
    vet = v3.client('vet')
    path = '/api/v1/v3/changes'
    for _ in range(11):
        event = vet.post(path, json=body(v3, 'health_record', {
            'event_type': 'vaccination', 'description': 'Tratamientos ficticios QA',
            'treatments': [VACCINE_TREATMENT] * 20,
        }))
        assert event.status_code == 201, event.text
    record = vet.get(f"/api/v1/v3/animals/{v3.animals['owner'].id}/record").json()
    assert len(record['health_events']) == 11
    assert len(record['treatments']) == 220
    assert all(len(event['treatments']) == 20 for event in record['health_events'])


def test_legacy_vaccination_without_product_remains_reviewable_but_cannot_apply(v3):
    owner = v3.client('owner')
    worker = v3.client('worker')
    animal = v3.animals['owner']
    payload = body(v3, 'health_record', {'event_type': 'vaccination', 'description': 'Propuesta antigua'})
    ident = v3.db.execute(text("""INSERT INTO change_requests(
        farm_id,requested_by,membership_id,action,animal_holding_id,animal_id,expected_version,payload,idempotency_key
        ) SELECT h.farm_id,:u,:m,'health_record',h.id,h.animal_id,:v,cast(:p AS jsonb),:k
        FROM animal_holdings h WHERE h.animal_id=:a RETURNING id"""), {
        'u': v3.users['worker'].id, 'm': v3.members['worker'].id, 'a': animal.id,
        'v': animal.version, 'p': json.dumps(payload['payload']), 'k': UUID(payload['idempotency_key']),
    }).scalar_one()
    v3.db.commit()

    retry = worker.post('/api/v1/v3/changes', json=payload)
    assert retry.json() == {'id': str(ident), 'status': 'pending'}
    path = f'/api/v1/v3/changes/{ident}/decision'
    assert owner.post(path, json={'decision': 'approved'}).status_code == 422
    rejected = owner.post(path, json={'decision': 'rejected', 'reason': 'Completar el producto en un nuevo reporte'})
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()['status'] == 'rejected'


@pytest.mark.parametrize('kind', ['vaccination', 'antibiotic'])
def test_complete_schedule_uses_original_kind_and_matching_evidence(v3, kind):
    vet = v3.client('vet')
    path = '/api/v1/v3/changes'
    planned = {'kind': kind, 'description': 'Atención QA', 'due_at': (utcnow() + timedelta(days=1)).isoformat()}
    created = vet.post(path, json=body(v3, 'health_schedule', planned))
    assert created.status_code == 201, created.text
    scheduled = {**planned, 'operation': 'complete', 'target_schedule_id': created.json()['entity_id']}
    observation = vet.post(path, json=body(v3, 'health_record', {'event_type': 'observation', 'description': 'Control QA'}))
    assert observation.status_code == 201, observation.text
    evidence = {**scheduled, 'completed_event_id': observation.json()['entity_id']}
    assert vet.post(path, json=body(v3, 'health_schedule', evidence)).status_code == 422
    assert vet.post(path, json=body(v3, 'health_schedule', {**evidence, 'kind': 'checkup'})).status_code == 422

    matching = vet.post(path, json=body(v3, 'health_record', {
        'event_type': kind, 'description': 'Administración QA', 'treatments': [VACCINE_TREATMENT]}))
    assert matching.status_code == 201, matching.text
    completed = vet.post(path, json=body(v3, 'health_schedule', {**evidence, 'completed_event_id': matching.json()['entity_id']}))
    assert completed.status_code == 201, completed.text
    record = vet.get(f"/api/v1/v3/animals/{v3.animals['owner'].id}/record").json()
    assert sum(s['operation'] == 'complete' for s in record['schedules']) == 1
    assert not any(s['effective'] for s in record['schedules'])


def test_veterinarian_cannot_change_lifecycle_or_battery_or_allocate_collars(v3):
    vet = v3.client('vet')
    response = vet.post('/api/v1/v3/changes', json=body(v3, 'animal_status', {'status': 'missing'}))
    assert response.status_code == 403, response.text
    response = vet.post('/api/v1/v3/changes', json={
        'action': 'battery_replacement', 'device_id': str(uuid4()),
        'payload': {'result': 'Fuera del permiso veterinario'}, 'idempotency_key': str(uuid4())})
    assert response.status_code == 403, response.text
    response = vet.post('/api/v1/assignments', json={
        'device_id': str(uuid4()), 'animal_id': str(v3.animals['owner'].id)})
    assert response.status_code == 403, response.text


def test_revoked_membership_is_removed_from_existing_session_context(v3):
    worker = v3.client('worker')
    before = worker.get('/api/v1/auth/me')
    assert before.status_code == 200 and before.json()['user']['farm_id'] == str(v3.farms['owner'].id)
    v3.members['worker'].valid_to = utcnow() - timedelta(seconds=1)
    v3.db.flush()
    after = worker.get('/api/v1/auth/me')
    assert after.status_code == 200, after.text
    assert after.json()['user']['farm_id'] is None and after.json()['user']['farms'] == []
    denied = worker.get(f"/api/v1/animals/{v3.animals['owner'].id}")
    assert denied.status_code == 403, denied.text
    assert worker.get(f"/api/v1/v3/animals/{v3.animals['owner'].id}/record").status_code in (403, 409)
    assert worker.post('/api/v1/auth/context', json={'farm_id': str(v3.farms['owner'].id)}).status_code == 403


def issue_enrol_invitation(v3, role, email, owner_key='owner'):
    owner = v3.client(owner_key)
    secret = enable_owner_mfa(v3, owner)
    response = operation_write(v3, owner, secret, 'POST', '/api/v1/v3/invitations',
        {'email': email, 'role_code': role})
    assert response.status_code == 201, response.text
    return response.json()['invitation_token']


def test_invitation_rejects_accounts_that_could_not_accept_it(v3):
    v3.users['viewer'].active = False
    v3.db.commit()
    owner = v3.client('owner')
    secret = enable_owner_mfa(v3, owner)
    for key, expected in (('admin', 403), ('viewer', 403), ('worker', 409), ('owner', 409), ('other_owner', 201)):
        response = operation_write(v3, owner, secret, 'POST', '/api/v1/v3/invitations',
                                   {'email': v3.users[key].username.upper(), 'role_code': 'veterinarian'})
        assert response.status_code == expected, (key, response.text)
    assert v3.db.execute(text('SELECT count(*) FROM invitations WHERE farm_id=:f'),
                         {'f': v3.farms['owner'].id}).scalar_one() == 1


def test_one_invitation_grants_the_selected_farms_only(v3):
    account = v3.farms['owner'].account_id
    second, third = (Farm(id=uuid4(), account_id=account, name=name, environment=settings().app_env)
                     for name in ('QA segundo', 'QA tercero'))
    v3.db.add_all([second, third])
    v3.db.commit()
    home, foreign = v3.farms['owner'], v3.farms['other_owner']
    owner = v3.client('owner')
    secret = enable_owner_mfa(v3, owner)

    def invite(email, *farms):
        return operation_write(v3, owner, secret, 'POST', '/api/v1/v3/invitations',
                               {'email': email, 'role_code': 'veterinarian', 'farm_ids': [str(f.id) for f in farms]})

    email = f'multi-{uuid4().hex}@qa.test'
    assert invite(email, home, foreign).status_code == 403
    assert invite(email).status_code == 422
    created = invite(email, home, second)
    assert created.status_code == 201, created.text
    listed = next(i for i in owner.get('/api/v1/v3/invitations').json()['items'] if i['email'] == email)
    assert listed['farm_names'] == sorted([home.name, second.name])
    visitor = v3.client('worker', login=False)
    token = {'token': created.json()['invitation_token']}
    assert visitor.post('/api/v1/v3/enrol/preview', json=token).json()['farm_names'] == sorted([home.name, second.name])
    assert visitor.post('/api/v1/v3/enrol', json={**token, 'password': PASSWORD, 'full_name': 'QA'}).status_code == 201

    def visible():
        logged = visitor.post('/api/v1/auth/login', json={'username': email, 'password': PASSWORD})
        return {farm['name']: farm['role'] for farm in logged.json()['user']['farms']}

    assert visible() == {home.name: 'veterinarian', second.name: 'veterinarian'}
    # La misma persona recibe después otro predio; los que ya tiene se rechazan con su nombre.
    repeated = invite(email, second, third)
    assert repeated.status_code == 409 and second.name in repeated.json()['detail']
    token = {'token': invite(email, third).json()['invitation_token']}
    assert visitor.post('/api/v1/v3/enrol', json={**token, 'password': PASSWORD}).status_code == 201
    assert visible().keys() == {home.name, second.name, third.name}
    # Un predio desactivado antes de aceptar no se concede.
    other = f'multi-{uuid4().hex}@qa.test'
    token = {'token': invite(other, home, third).json()['invitation_token']}
    third.active = False
    v3.db.commit()
    assert visitor.post('/api/v1/v3/enrol/preview', json=token).json()['farm_names'] == [home.name]


@pytest.mark.parametrize('role', ['worker', 'veterinarian'])
def test_owner_invitation_previews_and_enrols_each_collaborator_role(v3, role):
    email = f'enrol-{role}-{uuid4().hex}@qa.test'
    token = issue_enrol_invitation(v3, role, email)
    visitor = v3.client('worker', login=False)
    preview = visitor.post('/api/v1/v3/enrol/preview', json={'token': token})
    assert preview.status_code == 200, preview.text
    data = preview.json()
    assert set(data) == {'email', 'role_code', 'farm_names', 'expires_at', 'account_exists'}
    assert data['email'] == email and data['role_code'] == role
    assert data['farm_names'] == [v3.farms['owner'].name] and data['account_exists'] is False
    assert data['expires_at']
    # The role and farm are read-only facts from the invitation, not caller inputs.
    forged = visitor.post('/api/v1/v3/enrol', json={'token': token, 'password': PASSWORD,
        'full_name': 'Nuevo colaborador', 'role_code': 'admin', 'farm_id': str(v3.farms['other_owner'].id)})
    assert forged.status_code == 422, forged.text
    enrolled = visitor.post('/api/v1/v3/enrol', json={'token': token, 'password': PASSWORD,
        'full_name': 'Nuevo colaborador'})
    assert enrolled.status_code == 201 and enrolled.json() == {'enrolled': True, 'username': email}, enrolled.text
    identity = v3.db.scalar(select(User).where(User.username == email))
    member = v3.db.execute(text('SELECT role_code,farm_id FROM farm_memberships WHERE user_id=:u'), {'u': identity.id}).one()
    assert member.role_code == role and member.farm_id == v3.farms['owner'].id
    assert visitor.post('/api/v1/v3/enrol/preview', json={'token': token}).status_code == 401
    assert visitor.post('/api/v1/v3/enrol', json={'token': token, 'password': PASSWORD, 'full_name': 'Otra persona'}).status_code == 401
    logged = visitor.post('/api/v1/auth/login', json={'username': email, 'password': PASSWORD})
    assert logged.status_code == 200, logged.text
    assert logged.json()['user']['role'] == role and logged.json()['user']['farm_id'] == str(v3.farms['owner'].id)
    assert v3.db.execute(text("SELECT count(*) FROM audit_log WHERE actor_id=:u AND action='accept_invitation'"), {'u': identity.id}).scalar_one() == 1


def test_gmail_sends_invitation_and_confirms_acceptance_through_worker(v3, monkeypatch):
    cfg = settings()
    monkeypatch.setattr(cfg, 'invitation_email_enabled', True)
    monkeypatch.setattr(cfg, 'gmail_smtp_from', 'geocattle.qa@gmail.com')
    monkeypatch.setattr(cfg, 'gmail_smtp_app_password', 'simulated-app-password')
    monkeypatch.setattr(cfg, 'invitation_base_url', 'https://geocattle.qa.test')
    smtp = Mock()
    smtp.send_message.side_effect = [SMTPServerDisconnected('QA retry'), None, None]
    connect = Mock(return_value=smtp)
    monkeypatch.setattr('geocattle.invitation_mail.smtplib.SMTP_SSL', connect)

    owner = v3.client('owner')
    secret = enable_owner_mfa(v3, owner)
    path = '/api/v1/v3/invitations'
    recipient = f'collaborator-{uuid4().hex}@qa.test'
    response = operation_write(v3, owner, secret, 'POST', path, {'email': recipient, 'role_code': 'veterinarian'})
    assert response.status_code == 201, response.text
    invite = response.json()
    assert invite['delivery'] == 'queued'
    assert invite['invitation_url'] == f"https://geocattle.qa.test/#enrol={invite['invitation_token']}"
    assert owner.get(path).json()['items'][0]['email_status'] == 'pending'
    smtp.send_message.assert_not_called()

    get_mail = text('SELECT status,attempts,encrypted_token FROM invitation_mail WHERE invitation_id=:i AND kind=:k')
    mail = {'i': UUID(invite['id']), 'k': 'invitation'}
    assert invite['invitation_token'].encode() not in v3.db.execute(get_mail, mail).one().encrypted_token
    process_invitation_mail(v3.db)
    status = v3.db.execute(get_mail, mail).one()
    assert status.status == 'pending' and status.attempts == 1
    process_invitation_mail(v3.db)
    assert smtp.send_message.call_count == 1
    v3.db.execute(text('UPDATE invitation_mail SET next_attempt_at=now() WHERE invitation_id=:i'), mail)
    process_invitation_mail(v3.db)
    assert v3.db.execute(get_mail, mail).one() == ('sent', 2, None)
    assert owner.get(path).json()['items'][0]['email_status'] == 'sent'
    sent_invite = smtp.send_message.call_args.args[0]
    assert sent_invite['To'].addresses[0].addr_spec == recipient
    assert sent_invite['From'].addresses[0].addr_spec == cfg.gmail_smtp_from
    assert sent_invite['Message-ID'] == smtp.send_message.call_args_list[0].args[0]['Message-ID']
    assert invite['invitation_url'] in sent_invite.get_content()
    assert connect.call_args.args == ('smtp.gmail.com', 465)
    smtp.login.assert_called_with(cfg.gmail_smtp_from, cfg.gmail_smtp_app_password)

    visitor = v3.client('worker', login=False)
    token = {'token': invite['invitation_token']}
    assert visitor.post('/api/v1/v3/enrol/preview', json=token).status_code == 200
    assert owner.get(path).json()['items'][0]['acceptance_email_status'] is None
    details = {**token, 'password': PASSWORD, 'full_name': 'Veterinaria QA'}
    assert visitor.post('/api/v1/v3/enrol', json=details).status_code == 201
    assert visitor.post('/api/v1/v3/enrol', json=details).status_code == 401
    assert owner.get(path).json()['items'][0]['acceptance_email_status'] == 'pending'
    process_invitation_mail(v3.db)
    assert owner.get(path).json()['items'][0]['acceptance_email_status'] == 'sent'
    sent_confirmation = smtp.send_message.call_args.args[0]
    assert sent_confirmation['To'].addresses[0].addr_spec == v3.users['owner'].email
    assert 'Veterinaria QA' in sent_confirmation.get_content()
    assert invite['invitation_token'] not in sent_confirmation.get_content()
    assert smtp.send_message.call_count == 3

    expired = operation_write(v3, owner, secret, 'POST', path, {'email': f'expired-{uuid4().hex}@qa.test', 'role_code': 'worker'})
    assert expired.status_code == 201, expired.text
    mail['i'] = UUID(expired.json()['id'])
    v3.db.execute(text("UPDATE invitations SET expires_at=now()-interval '1 minute' WHERE id=:i"), mail)
    process_invitation_mail(v3.db)
    assert v3.db.execute(get_mail, mail).one() == ('expired', 0, None)
    assert smtp.send_message.call_count == 3


def test_invitation_filter_keeps_history_and_applies_before_limit(v3):
    owner = v3.client('owner')
    enable_owner_mfa(v3, owner)
    base_path = '/api/v1/v3/invitations'
    for state, farm in [('pending', 'owner'), ('accepted', 'owner'), ('revoked', 'owner'), ('foreign', 'other_owner')]:
        v3.db.execute(text("""INSERT INTO invitations(farm_id,email,role_code,token_hash,invited_by,
              expires_at,accepted_at,accepted_user_id,revoked_at,created_at)
            VALUES(:farm,:email,'worker',:token,:owner,
              now() + CASE WHEN :state='pending' THEN interval '1 day' ELSE interval '-1 day' END,
              CASE WHEN :state='accepted' THEN now()-interval '2 days' END,
              CASE WHEN :state='accepted' THEN :worker END,
              CASE WHEN :state='revoked' THEN now()-interval '2 days' END,
              now()-interval '3 days')"""), {'farm': v3.farms[farm].id, 'email': f'{state}@qa.test',
            'token': uuid4().hex, 'state': state, 'owner': v3.users[farm].id, 'worker': v3.users['worker'].id})
    v3.db.execute(text("""INSERT INTO invitations(farm_id,email,role_code,token_hash,invited_by,expires_at,created_at)
        SELECT :farm,'expired-'||n||'@qa.test','veterinarian',gen_random_uuid()::text,:owner,
          now(),now()-interval '2 days'+n*interval '1 second'
        FROM generate_series(1,101) AS n"""), {'farm': v3.farms['owner'].id, 'owner': v3.users['owner'].id})
    v3.db.commit()

    main = owner.get(f'{base_path}?view=main')
    assert main.status_code == 200, main.text
    assert {row['email']: row['status'] for row in main.json()['items']} == {
        'pending@qa.test': 'pending', 'accepted@qa.test': 'accepted', 'revoked@qa.test': 'revoked'}
    expired = owner.get(f'{base_path}?view=expired')
    assert expired.status_code == 200, expired.text
    history = expired.json()['items']
    assert len(history) == 100
    assert all(row['status'] == 'expired' and row['email'].startswith('expired-') for row in history)
    assert all('token_hash' not in row for row in history)
    assert owner.get(base_path).json()['items'] == history


@pytest.mark.parametrize('state,expected', [
    ('unknown', 401), ('expired', 401), ('accepted', 401), ('revoked', 401),
    ('inactive_farm', 403), ('inactive_account', 403), ('other_environment', 403),
])
def test_enrol_preview_and_acceptance_share_token_and_farm_validation(v3, state, expected):
    token = secrets.token_urlsafe(40)
    ident = uuid4()
    email = f'blocked-{uuid4().hex}@qa.test'
    if state != 'unknown':
        v3.db.execute(text("""INSERT INTO invitations(id,farm_id,email,role_code,token_hash,invited_by,expires_at)
            VALUES(:id,:farm,:email,'worker',:token,:owner,:expires)"""),
            {'id': ident, 'farm': v3.farms['owner'].id, 'email': email,
             'token': token_hash(token), 'owner': v3.users['owner'].id,
             'expires': utcnow() + timedelta(hours=48)})
    if state == 'expired':
        v3.db.execute(text('UPDATE invitations SET expires_at=:at WHERE id=:id'), {'at': utcnow()-timedelta(seconds=1), 'id': ident})
    elif state == 'accepted':
        v3.db.execute(text('UPDATE invitations SET accepted_at=now(),accepted_user_id=:u WHERE id=:id'), {'u': v3.users['worker'].id, 'id': ident})
    elif state == 'revoked':
        v3.db.execute(text('UPDATE invitations SET revoked_at=now() WHERE id=:id'), {'id': ident})
    elif state == 'inactive_farm':
        v3.farms['owner'].active = False
    elif state == 'inactive_account':
        v3.db.execute(text('UPDATE owner_accounts SET active=false WHERE id=:id'), {'id': v3.farms['owner'].account_id})
    elif state == 'other_environment':
        v3.farms['owner'].environment = 'development' if settings().app_env == 'simulation' else 'simulation'
    # Commit the fixture savepoint so rejected HTTP requests cannot undo its state.
    v3.db.commit()
    visitor = v3.client('worker', login=False)
    preview = visitor.post('/api/v1/v3/enrol/preview', json={'token': token})
    assert preview.status_code == expected, preview.text
    accepted = visitor.post('/api/v1/v3/enrol', json={'token': token, 'password': PASSWORD, 'full_name': 'No se debe crear'})
    assert accepted.status_code == expected, accepted.text
    assert v3.db.scalar(select(User).where(User.username == email)) is None


@pytest.mark.parametrize('payload', [
    {'password': 'short', 'full_name': 'Nombre nuevo'},
    {'password': PASSWORD},
])
def test_new_enrolment_still_requires_name_and_twelve_character_password(v3, payload):
    email = f'incomplete-{uuid4().hex}@qa.test'
    token = issue_enrol_invitation(v3, 'worker', email)
    visitor = v3.client('worker', login=False)
    rejected = visitor.post('/api/v1/v3/enrol', json={'token': token, **payload})
    assert rejected.status_code == 422, rejected.text
    assert v3.db.scalar(select(User).where(User.username == email)) is None
    assert visitor.post('/api/v1/v3/enrol/preview', json={'token': token}).status_code == 200


def test_existing_enrolment_uses_current_password_and_preserves_identity(v3):
    from geocattle.security import verify_password
    identity = v3.users['worker']
    existing_password = 'old8pass'
    existing_hash = hash_password(existing_password)
    identity.password_hash = existing_hash
    original_name = identity.full_name
    v3.db.commit()
    token = issue_enrol_invitation(v3, 'veterinarian', identity.username, owner_key='other_owner')
    visitor = v3.client('worker', login=False)
    preview = visitor.post('/api/v1/v3/enrol/preview', json={'token': token})
    assert preview.status_code == 200 and preview.json()['account_exists'] is True
    assert preview.json()['role_code'] == 'veterinarian' and preview.json()['farm_names'] == [v3.farms['other_owner'].name]
    wrong = visitor.post('/api/v1/v3/enrol', json={'token': token, 'password': 'unrelated-new-password', 'full_name': 'Do not rename'})
    assert wrong.status_code == 401, wrong.text
    assert visitor.post('/api/v1/v3/enrol/preview', json={'token': token}).status_code == 200
    accepted = visitor.post('/api/v1/v3/enrol', json={'token': token, 'password': existing_password, 'full_name': 'Do not rename'})
    assert accepted.status_code == 201, accepted.text
    v3.db.refresh(identity)
    assert identity.password_hash == existing_hash and identity.full_name == original_name
    assert verify_password(identity.password_hash, existing_password)
    assert not verify_password(identity.password_hash, 'unrelated-new-password')
    logged = visitor.post('/api/v1/auth/login', json={'username': identity.username, 'password': existing_password})
    assert logged.status_code == 200, logged.text
    visitor.headers['X-CSRF-Token'] = logged.json()['csrf_token']
    selected = visitor.post('/api/v1/auth/context', json={'farm_id': str(v3.farms['other_owner'].id)})
    assert selected.status_code == 200 and selected.json()['user']['role'] == 'veterinarian', selected.text


def test_admin_support_can_manage_members_but_cannot_invite_new_collaborators(v3):
    admin = v3.client('admin', login=False)
    challenge = admin.post('/api/v1/auth/login', json={'username': v3.users['admin'].username, 'password': PASSWORD})
    secret = challenge.json()['secret']
    verified = admin.post('/api/v1/auth/mfa/verify', json={'challenge_token': challenge.json()['challenge_token'], 'code': totp(secret)})
    assert verified.status_code == 200, verified.text
    admin.headers['X-CSRF-Token'] = verified.json()['csrf_token']
    context = admin.post('/api/v1/auth/context', json={'farm_id': str(v3.farms['owner'].id)})
    assert context.status_code == 200, context.text
    assert admin.get('/api/v1/v3/memberships').status_code == 200
    assert admin.get('/api/v1/v3/invitations').status_code == 200
    invitation = {'email': 'admin-cannot-invite@qa.test', 'role_code': 'worker'}
    denied = admin.post('/api/v1/v3/invitations', json=invitation)
    assert denied.status_code == 403, denied.text
    denied_operation = admin.post('/api/v1/auth/operation', json={'password': PASSWORD, 'code': totp(secret),
        'method': 'POST', 'path': '/api/v1/v3/invitations', 'payload': invitation})
    assert denied_operation.status_code == 403, denied_operation.text
    # Administrative support still manages already enrolled collaborators.
    v3.clock['value'] += 30
    member_path = f"/api/v1/v3/memberships/{v3.members['worker'].id}"
    body = {'active': False}
    operation = admin.post('/api/v1/auth/operation', json={'password': PASSWORD, 'code': totp(secret),
        'method': 'PATCH', 'path': member_path, 'payload': body})
    assert operation.status_code == 200, operation.text
    updated = admin.patch(member_path, json=body, headers={'X-Operation-Token': operation.json()['operation_token']})
    assert updated.status_code == 200 and updated.json()['active'] is False, updated.text


def report_health(v3, client, description):
    v3.db.expire_all()
    response = client.post('/api/v1/v3/changes', json=body(v3, 'health_record', {
        'event_type': 'vaccination', 'description': description, 'treatments': [VACCINE_TREATMENT]}))
    assert response.status_code == 201, response.text
    return response.json()['id']


def assert_user_cannot_be_deleted(v3, user_id):
    with pytest.raises(IntegrityError), v3.db.begin_nested():
        v3.db.execute(text('DELETE FROM users WHERE id=:u'), {'u': user_id})


def test_removing_a_worker_preserves_authored_records_and_allows_return(v3):
    worker, owner = v3.client('worker'), v3.client('owner')
    record = f"/api/v1/v3/animals/{v3.animals['owner'].id}/record"
    applied = report_health(v3, worker, 'Registro aprobado antes de la baja')
    assert owner.post(f'/api/v1/v3/changes/{applied}/decision', json={'decision': 'approved'}).status_code == 200
    pending = report_health(v3, worker, 'Registro pendiente al momento de la baja')
    before = owner.get(record).json()
    assert before['health_events'][0]['author_name'] == 'QA worker'

    secret = enable_owner_mfa(v3, owner)
    member = v3.members['worker'].id
    removed = operation_write(v3, owner, secret, 'PATCH', f'/api/v1/v3/memberships/{member}', {'active': False})
    assert removed.status_code == 200, removed.text
    # Pierde el acceso al predio, incluso con la sesión abierta.
    assert worker.get('/api/v1/auth/me').json()['user']['farms'] == []
    assert worker.get(record).status_code in (403, 409)
    # Sus registros, su autoría y la solicitud pendiente siguen visibles para el dueño.
    assert owner.get(record).json()['health_events'] == before['health_events']
    requests = {item['id']: item for item in owner.get('/api/v1/v3/changes').json()['items']}
    assert {requests[i]['requester_name'] for i in (applied, pending)} == {'QA worker'}
    assert (requests[applied]['status'], requests[pending]['status']) == ('applied', 'pending')
    closed = next(m for m in owner.get('/api/v1/v3/memberships').json()['items'] if m['id'] == str(member))
    assert closed['active'] is False and closed['full_name'] == 'QA worker'
    assert owner.post(f'/api/v1/v3/changes/{pending}/decision', json={'decision': 'approved'}).status_code == 409
    assert owner.post(f'/api/v1/v3/changes/{pending}/decision',
                      json={'decision': 'rejected', 'reason': 'Baja del trabajador'}).status_code == 200
    assert_user_cannot_be_deleted(v3, v3.users['worker'].id)

    # Vuelve con la misma identidad y una membresía nueva; la anterior conserva su período.
    invite = operation_write(v3, owner, secret, 'POST', '/api/v1/v3/invitations',
                             {'email': v3.users['worker'].username, 'role_code': 'worker'})
    assert worker.post('/api/v1/v3/enrol', json={'token': invite.json()['invitation_token'],
                                                 'password': PASSWORD}).status_code == 201
    assert worker.get(record).status_code == 200
    periods = v3.db.execute(text('SELECT valid_to IS NULL FROM farm_memberships WHERE user_id=:u'),
                            {'u': v3.users['worker'].id}).scalars().all()
    assert sorted(periods) == [False, True]


@pytest.mark.parametrize('profile', ['worker', 'viewer'])
def test_same_person_has_an_independent_role_in_each_farm(v3, profile):
    person, owner = v3.client(profile), v3.client('owner')
    home, other = (str(v3.farms[key].id) for key in ('owner', 'other_owner'))
    home_record = f"/api/v1/v3/animals/{v3.animals['owner'].id}/record"
    if profile == 'worker':
        request = report_health(v3, person, 'Registro en el primer predio')
        assert owner.post(f'/api/v1/v3/changes/{request}/decision', json={'decision': 'approved'}).status_code == 200
    before = owner.get(home_record).json()['health_events']

    token = issue_enrol_invitation(v3, 'veterinarian', v3.users[profile].username, owner_key='other_owner')
    assert person.post('/api/v1/v3/enrol', json={'token': token, 'password': PASSWORD}).status_code == 201

    def role_in(farm):
        response = person.post('/api/v1/auth/context', json={'farm_id': farm})
        assert response.status_code == 200, response.text
        return response.json()['user']['role']

    assert role_in(home) == profile
    assert role_in(other) == 'veterinarian'
    # En el segundo predio aplica directo como veterinario y no ve el primero.
    animal = v3.animals['other_owner']
    created = person.post('/api/v1/v3/changes', json={**body(v3, 'health_record', {'event_type': 'vaccination',
        'description': 'Registro en el segundo predio', 'treatments': [VACCINE_TREATMENT]}, animal.version),
        'animal_id': str(animal.id)})
    assert created.status_code == 201 and created.json()['status'] == 'applied', created.text
    assert person.get(home_record).status_code == 403

    # Cambiar el rol y luego retirar a la persona del primer predio no altera registros ni el segundo predio.
    secret = enable_owner_mfa(v3, owner)
    new_role = {'role_code': 'veterinarian', 'active': True}
    path = '/api/v1/v3/memberships/'
    if profile == 'worker':
        assert operation_write(v3, owner, secret, 'PATCH', path + str(v3.members[profile].id), new_role).status_code == 200
        assert role_in(home) == 'veterinarian'
        assert owner.get(home_record).json()['health_events'] == before
    current = next(m['id'] for m in owner.get('/api/v1/v3/memberships').json()['items']
                   if m['user_id'] == str(v3.users[profile].id) and m['valid_to'] is None)
    # La prueba corre en una sola transacción y now() no avanza: adelanta el cambio de rol una hora.
    for column in ('valid_to', 'valid_from'):
        v3.db.execute(text(f"UPDATE farm_memberships SET {column}={column}-interval '1 hour' "
                           f"WHERE user_id=:u AND farm_id=:f AND {column}=now()"), {'u': v3.users[profile].id, 'f': home})
    removed = operation_write(v3, owner, secret, 'PATCH', path + current, {'active': False})
    assert removed.status_code == 200, removed.text
    assert person.post('/api/v1/auth/context', json={'farm_id': home}).status_code == 403
    assert role_in(other) == 'veterinarian'
    assert owner.get(home_record).json()['health_events'] == before


def test_suspending_an_owner_preserves_farm_records_and_is_reversible(v3, monkeypatch):
    monkeypatch.setattr(settings(), 'admin_login_mfa', False)
    admin, owner, worker = v3.client('admin'), v3.client('owner'), v3.client('worker')
    admin.headers['X-CSRF-Token'] = admin.get('/api/v1/auth/me').json()['csrf_token']
    farm, account = v3.farms['owner'].id, v3.farms['owner'].account_id
    record = f"/api/v1/v3/animals/{v3.animals['owner'].id}/record"
    ident = report_health(v3, owner, 'Registro del dueño')
    before = owner.get(record).json()['health_events']
    assert before[0]['author_name'] == 'QA owner'

    assert admin.patch(f'/api/v1/v3/admin/owners/{account}', json={'active': False}).status_code == 200
    v3.db.expire_all()  # la sesión compartida de la prueba conserva los objetos previos al UPDATE
    assert owner.get('/api/v1/auth/me').status_code == 401
    assert owner.post('/api/v1/auth/login', json={'username': v3.users['owner'].username,
                                                  'password': PASSWORD}).status_code == 401
    # La cuenta cliente suspendida también cierra el predio a sus colaboradores, sin tocar sus membresías.
    assert worker.get('/api/v1/auth/me').json()['user']['farms'] == []
    assert v3.db.execute(text('SELECT valid_to FROM farm_memberships WHERE id=:i'),
                         {'i': v3.members['worker'].id}).scalar_one() is None
    # El administrador sigue consultando el predio con la autoría original.
    assert admin.post('/api/v1/auth/context', json={'farm_id': str(farm)}).status_code == 200
    assert admin.get(record).json()['health_events'] == before
    assert admin.get(f'/api/v1/v3/changes/{ident}').json()['requester_name'] == 'QA owner'
    assert_user_cannot_be_deleted(v3, v3.users['owner'].id)

    assert admin.patch(f'/api/v1/v3/admin/owners/{account}', json={'active': True}).status_code == 200
    v3.db.expire_all()
    restored = v3.client('owner')
    assert restored.get(record).json()['health_events'] == before
    assert [f['id'] for f in worker.get('/api/v1/auth/me').json()['user']['farms']] == [str(farm)]


@pytest.mark.parametrize('profile', ['worker', 'vet'])
def test_collaborators_cannot_issue_invitations_or_authorize_them(v3, profile):
    client = v3.client(profile)
    payload = {'email': f'{profile}-cannot-invite@qa.test', 'role_code': 'worker'}
    assert client.post('/api/v1/v3/invitations', json=payload).status_code == 403
    response = client.post('/api/v1/auth/operation', json={'password': PASSWORD, 'code': '000000',
        'method': 'POST', 'path': '/api/v1/v3/invitations', 'payload': payload})
    assert response.status_code == 403, response.text


@pytest.fixture
def development_v3(v3, monkeypatch):
    monkeypatch.setattr(settings(), 'app_env', 'development')
    monkeypatch.setattr(settings(), 'simulation_enabled', False)
    for farm in v3.farms.values():
        farm.environment = 'development'
    v3.db.commit()
    return v3


def test_radio_candidate_is_idempotent_through_approval(development_v3):
    v3 = development_v3
    route = '/api/v1/v3/device-candidates'
    ingest = '/api/v1/ingest/telemetry'
    owner = v3.client('owner')
    worker = v3.client('worker')
    other_owner = v3.client('other_owner')
    capture = v3.client('owner', login=False)
    hardware_id = f'GC-{uuid4().hex[:12].upper()}'
    headers = {'X-Ingest-Key': settings().ingest_key, 'X-Farm-ID': str(v3.farms['owner'].id)}
    packet = {
        'hardware_id': hardware_id, 'session_id': 'test-session', 'seq': 1,
        'observed_at': utcnow().isoformat(), 'gnss_valid': False, 'source': 'academic',
        'quality': {'period_ms': 45000},
    }

    assert owner.post('/api/v1/devices', json={
        'hardware_id': f'GC-{uuid4().hex[:12].upper()}', 'name': 'Collar 01', 'transport': 'academic',
    }).status_code == 201
    assert capture.post(ingest, json=packet).status_code == 401
    assert capture.post(ingest, json={**packet, 'source': 'sim'}, headers=headers).status_code == 422
    assert capture.post(ingest, json=packet, headers={'X-Ingest-Key': settings().ingest_key}).status_code == 409
    first = capture.post(ingest, json=packet, headers=headers)
    assert first.status_code == 201, first.text
    receipt = first.json()
    assert receipt['status'] == 'candidate' and receipt['duplicate'] is False
    assert capture.post(ingest, json=packet, headers=headers).json() == {**receipt, 'duplicate': True}

    later = capture.post(ingest, json={**packet, 'seq': 2}, headers=headers)
    assert later.status_code == 201 and later.json() == receipt, later.text
    candidate = owner.get(route, params={'status': 'pending'}).json()['items'][0]
    assert candidate['seen_count'] == 2
    assert candidate['id'] == receipt['id'] and candidate['source'] == 'radio'
    assert candidate['last_payload']['seq'] == 2
    assert candidate['last_payload']['latitude'] is None and candidate['last_payload']['longitude'] is None
    assert candidate['last_seen_at'] >= candidate['first_seen_at']
    assert candidate['interval_seconds'] == 45 and candidate['suggested_name'] == 'Collar 02'
    assert other_owner.get(route).json() == {'items': []}
    approve = f"{route}/{candidate['id']}/approve"
    dismiss = f"{route}/{candidate['id']}/dismiss"
    assert worker.post(approve, json={}).status_code == 403
    assert worker.post(dismiss).status_code == 403
    assert other_owner.post(approve, json={}).status_code == 403
    assert owner.post(approve, json={}, headers={'X-CSRF-Token': 'invalid'}).status_code == 403

    approved = owner.post(approve, json={})
    assert approved.status_code == 200, approved.text
    device = approved.json()['device']
    assert device['name'] == 'Collar 02' and device['interval_seconds'] == 45 and device['animal_id'] is None
    assert device in owner.get('/api/v1/devices').json()['items']
    assert approved.json()['candidate']['status'] == 'approved'
    assert owner.get(route).json() == {'items': []}
    assert owner.post(approve, json={}).status_code == 409
    assert capture.post(ingest, json=packet, headers=headers).json() == {**receipt, 'duplicate': True}
    assert v3.db.scalar(text('SELECT count(*) FROM telemetry WHERE device_id=:device'), {'device': device['id']}) == 0
    resolution = v3.db.execute(text('SELECT resolved_by, resolved_at, device_id FROM device_candidates WHERE id=:id'),
                               {'id': candidate['id']}).mappings().one()
    assert resolution['resolved_by'] == v3.users['owner'].id
    assert resolution['resolved_at'] and str(resolution['device_id']) == device['id']
    audit = v3.db.execute(text("""
        SELECT actor_id FROM audit_log WHERE object_type='device' AND object_id=:device AND action='create'
    """), {'device': device['id']}).scalar_one()
    assert audit == v3.users['owner'].id
    telemetry = capture.post(ingest, json={**packet, 'seq': 3}, headers=headers)
    assert telemetry.status_code == 201 and telemetry.json()['id'] != receipt['id'], telemetry.text
    assert v3.db.scalar(text('SELECT count(*) FROM telemetry WHERE device_id=:device'), {'device': device['id']}) == 1


def test_candidate_dismissal_manual_conflict_and_lorawan_defaults(development_v3):
    v3 = development_v3
    route = '/api/v1/v3/device-candidates'
    owner = v3.client('owner')
    hardware_id = f'GC-{uuid4().hex[:12].upper()}'
    descriptor = {
        'hardware_id': hardware_id, 'transport': 'lorawan', 'interval_seconds': 60,
        'firmware_version': 'QA 1', 'source': 'usb',
    }
    candidate = owner.post(route, json=descriptor)
    assert candidate.status_code == 201, candidate.text
    assert candidate.json()['last_payload'] == descriptor
    ident = candidate.json()['id']
    assert owner.post(f'{route}/{ident}/approve', json={}).status_code == 422
    dismissed = owner.post(f'{route}/{ident}/dismiss')
    assert dismissed.status_code == 200 and dismissed.json()['status'] == 'dismissed', dismissed.text
    assert owner.get(route).json() == {'items': []}
    assert owner.get(route, params={'status': 'dismissed'}).json()['items'][0]['id'] == ident

    capture = v3.client('owner', login=False)
    headers = {'X-Ingest-Key': settings().ingest_key, 'X-Farm-ID': str(v3.farms['owner'].id)}
    new_descriptor = {**descriptor, 'dev_eui': uuid4().hex[:16].upper()}
    assert capture.post(route, json=new_descriptor, headers={**headers, 'X-Ingest-Key': 'invalid'}).status_code == 401
    assert capture.post(route, json=new_descriptor, headers={**headers, 'X-Farm-ID': str(uuid4())}).status_code == 403
    renewed = capture.post(route, json=new_descriptor, headers=headers)
    assert renewed.status_code == 201 and renewed.json()['id'] != ident, renewed.text
    installed_at = utcnow().replace(microsecond=0)
    approved = owner.post(f"{route}/{renewed.json()['id']}/approve", json={
        'name': 'Prueba LoRaWAN', 'enabled': False, 'interval_seconds': 75,
        'installed_at': installed_at.isoformat(),
    })
    assert approved.status_code == 200, approved.text
    device = approved.json()['device']
    assert device['dev_eui'] == renewed.json()['dev_eui'] and device['enabled'] is False
    assert device['interval_seconds'] == 75 and device['name'] == 'Prueba LoRaWAN'
    stored = v3.db.execute(text('SELECT installed_at, firmware_version FROM devices WHERE id=:id'),
                           {'id': device['id']}).one()
    assert tuple(stored) == (installed_at, 'QA 1')

    other_descriptor = {**descriptor, 'hardware_id': f'GC-{uuid4().hex[:12].upper()}', 'transport': 'academic'}
    pending = owner.post(route, json=other_descriptor)
    assert pending.status_code == 201, pending.text
    manual = owner.post('/api/v1/devices', json={
        'hardware_id': other_descriptor['hardware_id'], 'transport': 'academic', 'name': 'Alta manual',
    })
    assert manual.status_code == 201, manual.text
    assert owner.post(f"{route}/{pending.json()['id']}/approve", json={}).status_code == 409
    assert owner.post(route, json=other_descriptor).status_code == 409


def test_collar_detection_lifecycle_and_device_origin_are_audited(development_v3):
    v3 = development_v3
    route = '/api/v1/v3/device-candidates'
    owner = v3.client('owner')
    capture = v3.client('owner', login=False)
    headers = {'X-Ingest-Key': settings().ingest_key, 'X-Farm-ID': str(v3.farms['owner'].id)}

    def entries(object_type, object_id):
        return v3.db.execute(text("""SELECT action, actor_id, actor_kind, farm_id, before, after FROM audit_log
            WHERE object_type=:kind AND object_id=:ident ORDER BY at, action"""),
            {'kind': object_type, 'ident': str(object_id)}).mappings().all()

    descriptor = {'hardware_id': f'GC-{uuid4().hex[:12].upper()}', 'transport': 'academic',
                  'interval_seconds': 45, 'source': 'usb'}
    first = owner.post(route, json=descriptor)
    assert first.status_code == 201, first.text
    assert owner.post(route, json=descriptor).json()['seen_count'] == 2
    approved = owner.post(f"{route}/{first.json()['id']}/approve", json={})
    assert approved.status_code == 200, approved.text
    device_id = approved.json()['device']['id']
    trail = entries('device_candidate', first.json()['id'])
    assert [row['action'] for row in trail] == ['detect', 'approve']
    assert all(row['actor_id'] == v3.users['owner'].id and row['farm_id'] == v3.farms['owner'].id for row in trail)
    assert trail[0]['actor_kind'] == 'user' and trail[0]['after']['source'] == 'usb'
    assert trail[1]['before']['status'] == 'pending' and trail[1]['after'] == {'status': 'approved', 'device_id': device_id}
    created = entries('device', device_id)
    assert [row['action'] for row in created] == ['create']
    assert created[0]['after']['origin'] == {'source': 'usb', 'candidate_id': first.json()['id']}

    radio = {'hardware_id': f'GC-{uuid4().hex[:12].upper()}', 'session_id': 'audit-session', 'seq': 1,
             'observed_at': utcnow().isoformat(), 'gnss_valid': False, 'source': 'academic'}
    receipt = capture.post('/api/v1/ingest/telemetry', json=radio, headers=headers)
    assert receipt.status_code == 201, receipt.text
    assert capture.post('/api/v1/ingest/telemetry', json={**radio, 'seq': 2}, headers=headers).status_code == 201
    assert owner.post(f"{route}/{receipt.json()['id']}/dismiss").status_code == 200
    trail = entries('device_candidate', receipt.json()['id'])
    assert [row['action'] for row in trail] == ['detect', 'dismiss']
    assert trail[0]['actor_id'] is None and trail[0]['actor_kind'] == 'service' and trail[0]['after']['source'] == 'radio'
    assert trail[1]['after']['status'] == 'dismissed'

    manual = owner.post('/api/v1/devices', json={
        'hardware_id': f'GC-{uuid4().hex[:12].upper()}', 'name': 'Alta manual auditada', 'transport': 'academic',
    })
    assert manual.status_code == 201, manual.text
    assert entries('device', manual.json()['id'])[0]['after']['origin'] == {'source': 'manual'}


def test_capture_farms_lists_active_physical_farms_for_the_usb_assistant(development_v3):
    v3 = development_v3
    route = '/api/v1/v3/device-candidates/capture-farms'
    capture = v3.client('owner', login=False)
    assert capture.get(route).status_code == 401
    assert capture.get(route, headers={'X-Ingest-Key': 'invalid'}).status_code == 401
    response = capture.get(route, headers={'X-Ingest-Key': settings().ingest_key})
    assert response.status_code == 200, response.text
    listed = {item['id'] for item in response.json()['items']}
    assert str(v3.farms['owner'].id) in listed
    expected = {str(farm.id) for farm in v3.db.scalars(select(Farm).where(
        Farm.environment == settings().app_env, Farm.active))}
    assert listed == expected


def test_simulation_refuses_physical_candidate_registration(v3, monkeypatch):
    monkeypatch.setattr(settings(), 'app_env', 'simulation')
    for farm in v3.farms.values():
        farm.environment = 'simulation'
    v3.db.commit()
    owner = v3.client('owner')
    descriptor = {
        'hardware_id': 'GC-0123456789AB', 'transport': 'academic', 'interval_seconds': 45, 'source': 'usb',
    }
    assert owner.post('/api/v1/v3/device-candidates', json=descriptor).status_code == 403
    capture = v3.client('owner', login=False)
    response = capture.post('/api/v1/ingest/telemetry', json={
        'hardware_id': descriptor['hardware_id'], 'session_id': 'test-session', 'seq': 1,
        'observed_at': utcnow().isoformat(), 'gnss_valid': False, 'source': 'academic',
    }, headers={'X-Ingest-Key': settings().ingest_key, 'X-Farm-ID': str(v3.farms['owner'].id)})
    assert response.status_code == 403, response.text
    assert owner.get('/api/v1/v3/device-candidates').json() == {'items': []}


def test_audit_rows_record_person_and_account_in_v1_and_v3_routes(v3):
    owner = v3.client('owner')
    sector = owner.post('/api/v1/sectors', json={'name': 'QA sector auditado'})
    assert sector.status_code == 201, sector.text
    assert owner.patch('/api/v1/v3/profile', json={'full_name': 'QA dueño auditado'}).status_code == 200
    rows = v3.db.execute(text("""SELECT object_type,actor_kind,account_id FROM audit_log
        WHERE actor_id=:u AND object_type IN ('sector','user') ORDER BY object_type"""),
        {'u': v3.users['owner'].id}).all()
    expected = v3.farms['owner'].account_id
    assert [(r.object_type, r.actor_kind, r.account_id) for r in rows] == [
        ('sector', 'user', expected), ('user', 'user', expected)]

def test_removed_animal_stops_health_reminders_and_pending_agenda(v3):
    from geocattle.v3_api import queue_health_reminders
    owner = v3.client('owner')

    def change(action, payload):
        result = owner.post('/api/v1/v3/changes', json=body(v3, action, payload, version=v3.animals['owner'].version))
        assert result.status_code == 201, result.text

    def reminders():
        queue_health_reminders(v3.db)
        return v3.db.execute(text('SELECT count(*) FROM notifications WHERE farm_id=:f AND schedule_id IS NOT NULL'),
                             {'f': v3.farms['owner'].id}).scalar_one()

    def agenda(**filters):
        result = owner.get('/api/v1/v3/animal-reports/agenda', params=filters)
        assert result.status_code == 200, result.text
        return [row[5] for row in result.json()['items']]

    change('health_schedule', {'kind': 'checkup', 'description': 'Control QA', 'due_at': utcnow().isoformat()})
    assert len(agenda()) == 1
    change('animal_status', {'status': 'stolen'})
    assert reminders() == 0
    assert agenda() == [] and agenda(animal_id=str(v3.animals['owner'].id)) == ['Sin efecto: bovino eliminado']
    change('animal_status', {'status': 'active'})
    assert reminders() == 1
