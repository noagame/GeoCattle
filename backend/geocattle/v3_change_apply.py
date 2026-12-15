"""Validación clínica y aplicación transaccional de solicitudes V3."""
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select

from . import change_requests as change_rules
from . import farm_access as access
from .audit_log import audit
from .domain import clear_animal_monitoring, end_collar_assignment
from .models import Animal, Assignment, Device, PastureAssignment, utcnow
from .v3_schemas import active_holding, notify, owner_id
from .v3_security import execute, one, rows


def checked_change(result):
    if isinstance(result, change_rules.Rejection):
        raise HTTPException(result.status_code, result.detail)
    return result


def normalized_payload(action, payload):
    return checked_change(change_rules.normalized_payload(action, payload, now=utcnow()))


def lock_change(db, key):
    # El rol restringido no puede bloquear filas inmutables de flujo; usamos lock consultivo transaccional.
    execute(db, 'SELECT pg_advisory_xact_lock(hashtextextended(:key,0))', key=key)


def original_health_event(db, *, target, farm_id, holding_id):
    event = one(
        db,
        """SELECT e.event_type,e.recorded_by,e.operation,
            EXISTS (SELECT 1 FROM health_events n WHERE n.target_event_id=e.id) AS superseded
        FROM health_events e WHERE e.id=:target AND e.farm_id=:farm_id AND e.animal_holding_id=:holding_id""",
        target=target,
        farm_id=farm_id,
        holding_id=holding_id,
    )
    return change_rules.OriginalEvent(**event) if event else None


def check_health_products(db, action, payload, farm_id, holding_id):
    if action != 'health_record':
        return
    target = change_rules.historical_target(payload)
    historical = (
        rows(
            db,
            """SELECT t.product_name,t.route FROM health_treatments t
        JOIN health_events e ON t.health_event_id=e.id AND t.farm_id=e.farm_id
        WHERE e.id=:e AND e.farm_id=:f AND e.animal_holding_id=:h AND e.event_type=:kind""",
            e=target,
            f=farm_id,
            h=holding_id,
            kind=payload['event_type'],
        )
        if target
        else []
    )
    checked_change(
        change_rules.validate_health_products(payload, ((t['product_name'], t['route']) for t in historical))
    )


def validate_health_products(db, payload, farm_id, holding_id):
    return check_health_products(db, 'health_record', payload, farm_id, holding_id)


def application_facts(db, request_row):
    action, payload = request_row['action'], request_row['payload']
    scope = {'farm_id': request_row['farm_id'], 'holding_id': request_row['animal_holding_id']}
    if action == 'health_record' and (target := payload.get('target_event_id')):
        original = original_health_event(db, target=target, **scope)
        membership_id = request_row['membership_id']
        member = one(db, 'SELECT role_code FROM farm_memberships WHERE id=:i', i=membership_id) if membership_id else None
        return {
            'original': original,
            'requester_id': request_row['requested_by'],
            'requester_role': member['role_code'] if member else None,
        }
    if action == 'health_schedule':
        target = payload.get('target_schedule_id')
        schedule = (
            one(
                db,
                """SELECT s.kind,s.operation,
                EXISTS (SELECT 1 FROM health_schedules n WHERE n.target_schedule_id=s.id) AS superseded
            FROM health_schedules s WHERE s.id=:target AND s.farm_id=:farm_id AND s.animal_holding_id=:holding_id""",
                target=target,
                **scope,
            )
            if target
            else None
        )
        completed = payload.get('completed_event_id')
        evidence = (
            one(
                db,
                """SELECT event_type FROM effective_health_events
            WHERE id=:completed AND farm_id=:farm_id AND animal_holding_id=:holding_id""",
                completed=completed,
                **scope,
            )
            if completed
            else None
        )
        return {
            'schedule': change_rules.SchedulePlan(**schedule) if schedule else None,
            'evidence_type': evidence['event_type'] if evidence else None,
        }
    return {}


def persist_application(db, r, actor, animal, plan):
    entity_id = animal.id if plan.entity_type == 'animals' else uuid4()
    common = {
        'id': entity_id,
        'farm_id': r['farm_id'],
        'holding_id': r['animal_holding_id'],
        'request_id': r['id'],
        'author_id': r['requested_by'],
    }
    match plan.entity_type:
        case 'animals':
            for name, value in plan.animal_updates.items():
                setattr(animal, name, value)
            if plan.measurements is not None:
                execute(
                    db,
                    """INSERT INTO animal_measurements
                    (id,farm_id,animal_holding_id,animal_id,request_id,weight_kg,height_cm)
                    VALUES(:measurement_id,:farm_id,:holding_id,:id,:request_id,:weight_kg,:height_cm)""",
                    **common,
                    measurement_id=uuid4(),
                    **plan.measurements,
                )
            if plan.close_assignments:
                for device_id in db.scalars(
                    select(Assignment.device_id).where(Assignment.animal_id == animal.id, Assignment.valid_to.is_(None))
                ).all():
                    access.entity(db, Device, device_id, actor, True)
                at = utcnow()
                for assignment in db.scalars(
                    select(Assignment).where(Assignment.animal_id == animal.id, Assignment.valid_to.is_(None)).with_for_update()
                ).all():
                    end_collar_assignment(db, assignment, actor, at)
                for zone in db.scalars(
                    select(PastureAssignment)
                    .where(PastureAssignment.animal_id == animal.id, PastureAssignment.valid_to.is_(None))
                    .with_for_update()
                ).all():
                    zone.valid_to = at
                    audit(db, actor, 'close', 'pasture_assignment', zone.id, after={'valid_to': at.isoformat()})
                clear_animal_monitoring(db, animal.id)
        case 'animal_reports':
            execute(
                db,
                """INSERT INTO animal_reports(id,farm_id,animal_holding_id,request_id,description)
                VALUES(:id,:farm_id,:holding_id,:request_id,:description)""",
                **common,
                **plan.values,
            )
        case 'maintenance':
            access.record(db, 'devices', r['device_id'], actor, True)
            execute(
                db,
                """INSERT INTO maintenance
                (id,farm_id,device_id,request_id,responsible_id,kind,battery_id,result,at)
                VALUES(:id,:farm_id,:device_id,:request_id,:author_id,'replacement',:battery_id,:result,now())""",
                **common,
                device_id=r['device_id'],
                **plan.values,
            )
        case 'health_events':
            execute(
                db,
                """INSERT INTO health_events
                (id,farm_id,animal_holding_id,request_id,event_type,operation,target_event_id,occurred_at,recorded_by,description,diagnosis)
                VALUES(:id,:farm_id,:holding_id,:request_id,:event_type,:operation,:target_event_id,:occurred_at,:author_id,:description,:diagnosis)""",
                **common,
                **plan.values,
            )
            for treatment in plan.treatments:
                execute(
                    db,
                    """INSERT INTO health_treatments
                    (id,farm_id,health_event_id,product_name,product_registration,batch_number,dose_value,dose_unit,route,
                     administered_at,withdrawal_meat_until,withdrawal_milk_until,withdrawal_basis)
                    VALUES(:id,:farm_id,:event_id,:product_name,:product_registration,:batch_number,:dose_value,:dose_unit,:route,
                           :administered_at,:withdrawal_meat_until,:withdrawal_milk_until,:withdrawal_basis)""",
                    id=uuid4(),
                    farm_id=r['farm_id'],
                    event_id=entity_id,
                    **treatment,
                )
        case 'health_schedules':
            execute(
                db,
                """INSERT INTO health_schedules
                (id,farm_id,animal_holding_id,request_id,kind,description,due_at,operation,target_schedule_id,completed_event_id,created_by)
                VALUES(:id,:farm_id,:holding_id,:request_id,:kind,:description,:due_at,:operation,:target_schedule_id,:completed_event_id,:author_id)""",
                **common,
                **plan.values,
            )
    if animal:
        animal.version += 1
        db.flush()
    return entity_id


def apply_change(db, r, actor, decision, reason=None, trust_id=None):
    # El bloqueo sobre el animal padre serializa todas las actualizaciones clínicas y versiones optimistas.
    animal = holding = None
    if r['animal_id']:
        animal = db.scalar(
            select(Animal).where(Animal.id == r['animal_id'], Animal.farm_id == r['farm_id']).with_for_update()
        )
        if not animal:
            raise HTTPException(403, 'Animal fuera del predio')
        checked_change(change_rules.application_version_error(r['expected_version'], animal.version))
        holding = active_holding(db, animal.id, r['farm_id'])
        checked_change(change_rules.holding_error(r['animal_holding_id'], holding['id']))
    now = utcnow()
    plan = checked_change(
        change_rules.plan_application(
            r['action'], r['payload'], now=now, holding=holding, **application_facts(db, r),
        )
    )
    execute(
        db,
        'INSERT INTO change_decisions(request_id,decided_by,decision,trust_grant_id,reason) VALUES(:r,:u,:d,:t,:n)',
        r=r['id'], u=actor.id, d=decision, t=trust_id, n=reason,
    )
    entity_id = persist_application(db, r, actor, animal, plan)
    entity_type = plan.entity_type
    execute(
        db,
        'INSERT INTO change_applications(request_id,entity_type,entity_id) VALUES(:r,:k,:i)',
        r=r['id'], k=entity_type, i=entity_id,
    )
    audit(
        db, actor, 'change_applied', entity_type, entity_id,
        after={'request_id': str(r['id']), 'action': r['action'], 'decision': decision},
    )
    recipient = owner_id(db, r['farm_id'])
    if recipient:
        notify(db, r['farm_id'], recipient, 'Cambio aplicado: ' + r['action'], r['id'])
    if recipient != r['requested_by']:
        notify(db, r['farm_id'], r['requested_by'], 'Tu solicitud fue aplicada', r['id'])
    return {'id': r['id'], 'status': 'applied', 'decision': decision, 'entity_id': entity_id, 'entity_type': entity_type}
