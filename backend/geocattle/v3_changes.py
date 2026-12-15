"""Endpoints de solicitudes V3 y ficha sanitaria del bovino."""
import json
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import select

from . import change_requests as change_rules
from . import farm_access as access
from .audit_log import audit
from .change_requests import HEALTH_PRODUCT_POLICIES
from .db import get_db
from .farm_access import can, ensure, farm_scope
from .mirror_api import queue_write
from .mirror_policy import WRITE_DENIED, mirror_write
from .mirror_replay import replay_for
from .models import Animal
from .security import current_user
from .settings import settings
from .v3_change_apply import (
    apply_change,
    check_health_products,
    checked_change,
    lock_change as lock_change,
    normalized_payload as normalized_payload,
    original_health_event,
)
from .v3_schemas import ChangeIn, DecisionIn, active_holding, membership, notify, owner_id
from .v3_security import execute, one, rows

router = APIRouter(prefix='/api/v1/v3', tags=['Role workspaces V3'])


def change_rows(db, user, ident=None, status=None, limit=100, offset=0):
    where = 'r.farm_id=:f'
    args = {'f': farm_scope(user)}
    if not can(user, 'changes.review'):
        where += ' AND r.requested_by=:u'
        args['u'] = user.id
    if ident is not None:
        where += ' AND r.id=:id'
        args['id'] = ident
    if status == 'pending':
        where += ' AND d.request_id IS NULL'
    elif status == 'applied':
        where += ' AND x.request_id IS NOT NULL'
    elif status == 'rejected':
        where += " AND d.decision='rejected'"
    source = (
        """ FROM change_requests r JOIN users u ON u.id=r.requested_by
      LEFT JOIN change_decisions d ON d.request_id=r.id LEFT JOIN change_applications x ON x.request_id=r.id
      LEFT JOIN animals a ON a.id=r.animal_id WHERE """
        + where
    )
    items = rows(
        db,
        """SELECT r.*,coalesce(nullif(u.full_name,''),u.username) AS requester_name,
      CASE WHEN d.decision='rejected' THEN 'rejected' WHEN x.request_id IS NOT NULL THEN 'applied' ELSE 'pending' END AS status,
      d.decision,d.reason,x.entity_type,x.entity_id,a.diio"""
        + source
        + ' ORDER BY r.created_at DESC,r.id DESC LIMIT :limit OFFSET :offset',
        limit=limit,
        offset=offset,
        **args,
    )
    total = len(items) if ident is not None else one(db, 'SELECT count(*) AS n' + source, **args)['n']
    return {'items': items, 'total': total}


@router.get('/changes')
def changes(
    status: Literal['pending', 'applied', 'rejected'] | None = None,
    limit: int = Query(100, ge=1, le=100),
    offset: int = Query(0, ge=0),
    user=Depends(current_user),
    db=Depends(get_db, scope='function'),
):
    return change_rows(db, user, status=status, limit=limit, offset=offset)


@router.get('/changes/{ident}')
def change_detail(ident: UUID, user=Depends(current_user), db=Depends(get_db, scope='function')):
    items = change_rows(db, user, ident=ident)['items']
    if not items:
        raise HTTPException(404, 'Solicitud no disponible en este predio')
    return items[0]


@router.get('/health/product-policies')
def health_product_policies(_user=Depends(current_user)):
    return HEALTH_PRODUCT_POLICIES


@router.post('/changes', status_code=201, name='submit')
@mirror_write('change')
def submit_change(body: ChangeIn, request: Request, user=Depends(current_user), db=Depends(get_db, scope='function')):
    if settings().mirror_mode == 'replica' and user.base_role == 'admin':
        farm_scope(user)
    queued = queue_write(request, db, user, body)
    if queued is not None:
        return queued
    replay = replay_for(request)
    remote = replay is not None and replay.kind == 'remote_change'
    if remote:
        body = body.model_copy(update={'idempotency_key': replay.outbox_id})
    return submit(body, user, db, remote=remote)


def submit(body: ChangeIn, user, db, *, remote=False):
    farm_id = farm_scope(user)
    ensure(user, 'changes.propose')
    checked_change(change_rules.action_error(user.role, body.action))
    p = normalized_payload(body.action, body.payload)
    checked_change(change_rules.worker_report_error(user.role, body.action, p))
    lock_change(db, f'geocattle:change-submission:{user.id}:{body.idempotency_key}')
    old = one(db, 'SELECT * FROM change_requests WHERE requested_by=:u AND idempotency_key=:k', u=user.id, k=body.idempotency_key)
    if old:
        if (
            old['farm_id'] != farm_id
            or old['action'] != body.action
            or old['payload'] != p
            or old['animal_id'] != body.animal_id
            or old['device_id'] != body.device_id
        ):
            raise HTTPException(409, 'La clave de idempotencia ya representa otra operación')
        item = one(db, 'SELECT decision FROM change_decisions WHERE request_id=:r', r=old['id'])
        return {
            'id': old['id'],
            'status': 'rejected' if item and item['decision'] == 'rejected' else 'applied' if item else 'pending',
        }
    holding = None
    if body.action == 'battery_replacement':
        if not body.device_id:
            raise HTTPException(422, 'Selecciona módulo')
        access.record(db, 'devices', body.device_id, user, True)
    else:
        if not body.animal_id:
            raise HTTPException(422, 'Selecciona bovino')
        animal = db.scalar(select(Animal).where(Animal.id == body.animal_id, Animal.farm_id == farm_id).with_for_update())
        if not animal:
            raise HTTPException(403, 'Animal no autorizado')
        holding = active_holding(db, body.animal_id, farm_id)
        checked_change(change_rules.submission_version_error(body.expected_version, animal.version))
    if user.role == 'worker' and body.action == 'health_record' and p.get('target_event_id'):
        original = original_health_event(db, target=p['target_event_id'], farm_id=farm_id, holding_id=holding['id'])
        checked_change(change_rules.worker_correction_error(user.role, user.id, original))
    needs_membership = not can(user, 'farm.manage')
    m = membership(db, user) if needs_membership else None
    if needs_membership and not m:
        raise HTTPException(403, 'Membresía no vigente')
    if body.action == 'health_record':
        check_health_products(db, body.action, p, farm_id, holding['id'])
    ident = uuid4()
    execute(
        db,
        'INSERT INTO change_requests(id,farm_id,requested_by,membership_id,action,animal_holding_id,animal_id,device_id,expected_version,payload,idempotency_key) VALUES(:i,:f,:u,:m,:a,:h,:animal,:d,:v,CAST(:p AS jsonb),:k)',
        i=ident, f=farm_id, u=user.id, m=m['id'] if m else None, a=body.action,
        h=holding['id'] if holding else None, animal=body.animal_id if holding else None,
        d=body.device_id, v=body.expected_version, p=json.dumps(p), k=body.idempotency_key,
    )
    r = one(db, 'SELECT * FROM change_requests WHERE id=:i', i=ident)
    trust = None
    if user.role == 'worker':
        trust = one(
            db,
            'SELECT * FROM trust_grants WHERE membership_id=:m AND action=:a AND valid_from<=now() AND (valid_to IS NULL OR valid_to>now()) FOR UPDATE',
            m=m['id'], a=body.action,
        )
    if change_rules.submission_mode(user, remote=remote, trusted=bool(trust)) == 'direct':
        return apply_change(db, r, user, 'direct', trust_id=trust['id'] if trust else None)
    recipient = owner_id(db, farm_id)
    if recipient:
        notify(db, farm_id, recipient, 'Solicitud pendiente: ' + body.action, ident)
    audit(db, user, 'change_submitted', 'change_request', ident, after={'action': body.action})
    return {'id': ident, 'status': 'pending'}


@router.post('/changes/{ident}/decision')
@mirror_write('admin_order')
def decide(
    ident: UUID,
    body: DecisionIn,
    request: Request,
    user=Depends(current_user),
    db=Depends(get_db, scope='function'),
):
    if settings().mirror_mode == 'replica' and user.base_role != 'admin':
        raise HTTPException(403, WRITE_DENIED)
    ensure(user, 'changes.review')
    r = access.record(db, 'change_requests', ident, user)
    if (settings().mirror_mode == 'replica' or replay_for(request) is not None) and r['action'] == 'battery_replacement':
        raise HTTPException(403, WRITE_DENIED)
    queued = queue_write(request, db, user, body)
    if queued is not None:
        return queued
    lock_change(db, f'geocattle:change-decision:{ident}')
    existing = one(db, 'SELECT * FROM change_decisions WHERE request_id=:r', r=ident)
    if existing:
        if existing['decision'] != body.decision:
            raise HTTPException(409, 'La solicitud ya tiene otra decisión')
        return {
            'id': ident,
            'status': 'rejected' if existing['decision'] == 'rejected' else 'applied',
            'decision': existing['decision'],
        }
    if body.decision == 'approved':
        author = one(db, 'SELECT active FROM users WHERE id=:u', u=r['requested_by'])
        member_active = not r['membership_id'] or bool(
            one(
                db,
                'SELECT id FROM farm_memberships WHERE id=:i AND valid_from<=now() AND (valid_to IS NULL OR valid_to>now())',
                i=r['membership_id'],
            )
        )
        checked_change(
            change_rules.approval_error(author_active=bool(author and author['active']), membership_active=member_active)
        )
        if r['action'] == 'health_record':
            check_health_products(db, r['action'], r['payload'], r['farm_id'], r['animal_holding_id'])
        return apply_change(db, r, user, 'approved', body.reason)
    checked_change(change_rules.rejection_reason_error(body.reason))
    execute(
        db,
        "INSERT INTO change_decisions(request_id,decided_by,decision,reason) VALUES(:r,:u,'rejected',:n)",
        r=ident, u=user.id, n=body.reason,
    )
    notify(db, r['farm_id'], r['requested_by'], 'Solicitud rechazada: ' + body.reason, ident)
    audit(db, user, 'change_rejected', 'change_request', ident, after={'reason': body.reason})
    return {'id': ident, 'status': 'rejected'}


@router.get('/animals/{ident}/record')
def record(ident: UUID, user=Depends(current_user), db=Depends(get_db, scope='function')):
    a = access.record(db, 'animals', ident, user)
    h = rows(db, 'SELECT id FROM animal_holdings WHERE animal_id=:a AND farm_id=:f', a=ident, f=user.farm_id)
    ids = [x['id'] for x in h]
    if not ids:
        return {'animal': a, 'health_events': [], 'treatments': [], 'schedules': [], 'measurements': [], 'reports': [], 'pending': []}
    events = rows(
        db,
        "SELECT e.*,coalesce(nullif(u.full_name,''),u.username) AS author_name,NOT EXISTS(SELECT 1 FROM health_events n WHERE n.target_event_id=e.id) AND e.operation<>'void' AS effective FROM health_events e JOIN users u ON u.id=e.recorded_by WHERE e.animal_holding_id=ANY(:ids) ORDER BY e.occurred_at DESC LIMIT 100",
        ids=ids,
    )
    treatments = (
        rows(
            db,
            'SELECT * FROM health_treatments WHERE health_event_id=ANY(:ids) ORDER BY administered_at DESC,id',
            ids=[event['id'] for event in events],
        )
        if events
        else []
    )
    treatments_by_event = {}
    for item in treatments:
        treatments_by_event.setdefault(item['health_event_id'], []).append(item)
    for event in events:
        event['treatments'] = treatments_by_event.get(event['id'], [])
    schedules = rows(
        db,
        "SELECT s.*,NOT EXISTS(SELECT 1 FROM health_schedules n WHERE n.target_schedule_id=s.id) AND s.operation IN ('plan','replace') AS effective FROM health_schedules s WHERE s.animal_holding_id=ANY(:ids) ORDER BY effective DESC,due_at LIMIT 100",
        ids=ids,
    )
    pending = rows(
        db,
        "SELECT r.id,r.action,r.payload,r.created_at FROM change_requests r WHERE r.animal_id=:a AND r.farm_id=:f AND NOT EXISTS(SELECT 1 FROM change_decisions d WHERE d.request_id=r.id) ORDER BY r.created_at DESC LIMIT 100",
        a=ident, f=user.farm_id,
    )
    return {
        'animal': a,
        'health_events': events,
        'treatments': treatments,
        'schedules': schedules,
        'measurements': rows(db, 'SELECT * FROM animal_measurements WHERE animal_holding_id=ANY(:ids) ORDER BY measured_at DESC LIMIT 100', ids=ids),
        'reports': rows(db, 'SELECT * FROM animal_reports WHERE animal_holding_id=ANY(:ids) ORDER BY occurred_at DESC LIMIT 100', ids=ids),
        'pending': pending,
        'pending_health_warning': any(x['action'] == 'health_record' for x in pending),
    }
