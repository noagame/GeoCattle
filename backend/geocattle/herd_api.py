"""Rutas de tablero, rebaño, collares y asignaciones sobre /api/v1."""
from datetime import datetime
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, or_, select, text

from .change_requests import REMOVED_STATUSES
from .db import get_db
from .device_candidates import lock_device_identity
from .device_inventory import create_inventory_device, delete_inventory_device, device_json, devices_json
from .domain import append_audit, at_time, clear_animal_monitoring, end_collar_assignment
from .farm_access import OUTSIDE_FARM, entity, farm_scope, owner
from .farm_period import check_instants
from .legacy_serializers import animals_json, escape_like, events_json, telemetry_json, valid_effective
from .models import Animal, Assignment, Device, Event, Farm, Geofence, PastureAssignment, Sector, Telemetry, utcnow
from .schemas import AnimalIn, AnimalPatch, AssignmentClose, AssignmentIn, DeviceIn, DevicePatch
from .security import current_user
from .v3_schemas import active_holding
from .v3_security import execute

router = APIRouter(prefix='/api/v1')


@router.get('/dashboard')
def dashboard(user=Depends(current_user), db=Depends(get_db, scope='function')):
    farm = db.get(Farm, user.farm_id) if user.farm_id else None
    if not farm:
        raise HTTPException(409, 'Selecciona o crea un predio para consultar monitoreo')
    animal_rows = animals_json(
        db,
        db.scalars(select(Animal).where(Animal.farm_id == user.farm_id, Animal.enabled.is_(True)).order_by(Animal.diio)).all(),
    )
    event_rows = db.scalars(
        select(Event).where(Event.farm_id == user.farm_id, Event.condition == 'active').order_by(Event.opened_at.desc())
    ).all()
    summary = {
        'total': len(animal_rows),
        **{s: sum(a['status'] == s for a in animal_rows) for s in ('normal', 'warning', 'critical', 'unknown')},
        'active_events': len(event_rows),
    }
    return {
        'farm': {'id': farm.id, 'name': farm.name, 'environment': farm.environment},
        'summary': summary,
        'animals': animal_rows,
        'events': events_json(db, event_rows),
        'sectors': [{'id': s.id, 'name': s.name} for s in db.scalars(select(Sector).where(Sector.farm_id == farm.id)).all()],
    }


@router.get('/animals')
def animals(
    q: str = Query(default='', max_length=100),
    sector_id: UUID | None = None,
    registry: Literal['active', 'removed', 'all'] = 'active',
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    user=Depends(current_user),
    db=Depends(get_db, scope='function'),
):
    query = select(Animal).where(Animal.farm_id == user.farm_id)
    if registry != 'all':
        query = query.where(
            Animal.status.in_(REMOVED_STATUSES) if registry == 'removed' else Animal.status.not_in(REMOVED_STATUSES)
        )
    if q:
        escaped = f'%{escape_like(q)}%'
        query = query.where(or_(Animal.diio.ilike(escaped, escape='\\'), Animal.name.ilike(escaped, escape='\\')))
    if sector_id:
        entity(db, Sector, sector_id, user)
        query = query.where(Animal.sector_id == sector_id)
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    return {'items': animals_json(db, db.scalars(query.order_by(Animal.diio).limit(limit).offset(offset)).all()), 'total': total}


@router.get('/animals/{animal_id}')
def animal(animal_id: UUID, user=Depends(current_user), db=Depends(get_db, scope='function')):
    a = entity(db, Animal, animal_id, user)
    result = animals_json(db, [a])[0]
    at = utcnow()
    collar = db.scalar(
        select(Assignment).where(Assignment.animal_id == a.id, Assignment.farm_id == user.farm_id, at_time(Assignment, at))
    )
    zone = (
        db.execute(
            text(
                """SELECT x.id,x.geofence_id,g.name AS geofence_name,g.version AS geofence_version,
        g.sector_id,s.name AS sector_name,x.valid_from,x.valid_to
        FROM pasture_assignments x JOIN geofences g ON g.id=x.geofence_id JOIN sectors s ON s.id=g.sector_id
        WHERE x.animal_id=:animal AND x.farm_id=:farm AND x.valid_from<=:at AND (x.valid_to IS NULL OR x.valid_to>:at)"""
            ),
            {'animal': a.id, 'farm': user.farm_id, 'at': at},
        )
        .mappings()
        .first()
    )
    result['collar_assignment'] = (
        {'id': collar.id, 'device_id': collar.device_id, 'valid_from': collar.valid_from, 'valid_to': collar.valid_to}
        if collar
        else None
    )
    result['pasture_assignment'] = dict(zone) if zone else None
    return result


@router.get('/animals/{animal_id}/assignments')
def association_history(
    animal_id: UUID,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    user=Depends(current_user),
    db=Depends(get_db, scope='function'),
):
    entity(db, Animal, animal_id, user)
    params = {'animal': animal_id, 'farm': user.farm_id, 'at': utcnow(), 'limit': limit, 'offset': offset}
    total = db.scalar(
        text(
            """SELECT (SELECT count(*) FROM assignments WHERE animal_id=:animal AND farm_id=:farm)
        +(SELECT count(*) FROM pasture_assignments WHERE animal_id=:animal AND farm_id=:farm)"""
        ),
        params,
    )
    items = (
        db.execute(
            text(
                """SELECT history.*,(valid_from<=:at AND (valid_to IS NULL OR valid_to>:at)) AS active FROM (
        SELECT x.id,'collar' AS kind,x.valid_from,x.valid_to,x.assigned_by,
            coalesce(nullif(u.full_name,''),u.username) AS assigned_by_name,
            x.device_id,d.name AS device_name,d.hardware_id,
            NULL::uuid AS geofence_id,NULL::text AS geofence_name,NULL::integer AS geofence_version,NULL::uuid AS sector_id,NULL::text AS sector_name
        FROM assignments x JOIN devices d ON d.id=x.device_id LEFT JOIN users u ON u.id=x.assigned_by
        WHERE x.animal_id=:animal AND x.farm_id=:farm
        UNION ALL
        SELECT x.id,'pasture' AS kind,x.valid_from,x.valid_to,x.assigned_by,
            coalesce(nullif(u.full_name,''),u.username) AS assigned_by_name,
            NULL::uuid AS device_id,NULL::text AS device_name,NULL::text AS hardware_id,
            x.geofence_id,g.name AS geofence_name,g.version AS geofence_version,g.sector_id,s.name AS sector_name
        FROM pasture_assignments x JOIN geofences g ON g.id=x.geofence_id JOIN sectors s ON s.id=g.sector_id LEFT JOIN users u ON u.id=x.assigned_by
        WHERE x.animal_id=:animal AND x.farm_id=:farm
        ) history ORDER BY valid_from DESC,id DESC LIMIT :limit OFFSET :offset"""
            ),
            params,
        )
        .mappings()
        .all()
    )
    return {'items': [dict(row) for row in items], 'total': total}


@router.post('/animals', status_code=201)
def create_animal(body: AnimalIn, user=Depends(owner), db=Depends(get_db, scope='function')):
    farm_id = farm_scope(user)
    if body.sector_id:
        sector = entity(db, Sector, body.sector_id, user)
        if not sector.active:
            raise HTTPException(409, 'Seleccione un sector activo')
    # Solo se informa del predio activo: el DIIO de otro predio conserva el conflicto genérico.
    existing = db.scalar(select(Animal).where(Animal.farm_id == farm_id, Animal.diio == body.diio))
    if existing:
        raise HTTPException(
            409,
            'Ese DIIO pertenece a un animal eliminado. Búscalo en Eliminados y restáuralo'
            if existing.status in REMOVED_STATUSES
            else 'Ya hay un animal registrado con ese DIIO en el predio',
        )
    a = Animal(id=uuid4(), farm_id=farm_id, **body.model_dump())
    db.add(a)
    db.flush()
    append_audit(db, farm_id, user.id, 'animal', a.id, 'create', after=body.model_dump(mode='json'))
    execute(
        db,
        "INSERT INTO animal_holdings(id,animal_id,farm_id,valid_from,reason) VALUES(:id,:a,:f,now(),'registration')",
        id=uuid4(),
        a=a.id,
        f=a.farm_id,
    )
    return animals_json(db, [a])[0]


@router.patch('/animals/{animal_id}')
def update_animal(animal_id: UUID, body: AnimalPatch, user=Depends(owner), db=Depends(get_db, scope='function')):
    a = entity(db, Animal, animal_id, user, True)
    if a.status in REMOVED_STATUSES:
        raise HTTPException(409, 'El animal está eliminado del registro. Restáuralo antes de editarlo')
    changes = body.model_dump(exclude_unset=True)
    if any(changes.get(k) is None for k in ('name', 'orientation', 'enabled') if k in changes):
        raise HTTPException(422, 'Nombre orientación y habilitación no pueden ser nulos')
    if body.sector_id:
        sector = entity(db, Sector, body.sector_id, user)
        if not sector.active and body.sector_id != a.sector_id:
            raise HTTPException(409, 'Seleccione un sector activo')
    if 'sector_id' in changes:
        zone = db.scalar(select(PastureAssignment).where(PastureAssignment.animal_id == a.id, at_time(PastureAssignment, utcnow())))
        if zone and db.get(Geofence, zone.geofence_id).sector_id != changes['sector_id']:
            raise HTTPException(
                409,
                'El animal tiene una zona de pastoreo vigente. Cambia la zona de pastoreo para actualizar su sector y conservar el historial',
            )
    before = {k: str(getattr(a, k)) for k in changes}
    for k, v in changes.items():
        setattr(a, k, v)
    a.version += 1
    db.flush()
    append_audit(db, user.farm_id, user.id, 'animal', a.id, 'update', before, body.model_dump(mode='json', exclude_unset=True))
    return animals_json(db, [a])[0]


@router.get('/animals/{animal_id}/history')
def history(
    animal_id: UUID,
    start: datetime | None = None,
    end: datetime | None = None,
    limit: int = Query(500, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    user=Depends(current_user),
    db=Depends(get_db, scope='function'),
):
    entity(db, Animal, animal_id, user)
    check_instants(start, end)
    query = select(Telemetry).where(Telemetry.animal_id == animal_id, Telemetry.farm_id == user.farm_id)
    if start:
        query = query.where(Telemetry.observed_at >= start)
    if end:
        query = query.where(Telemetry.observed_at < end)
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    return {
        'items': [telemetry_json(t) for t in db.scalars(query.order_by(Telemetry.observed_at, Telemetry.id).limit(limit).offset(offset)).all()],
        'total': total,
    }


@router.get('/devices')
def devices(user=Depends(current_user), db=Depends(get_db, scope='function')):
    items = devices_json(db, user.farm_id)
    return {'items': items, 'total': len(items)}


@router.post('/devices', status_code=201)
def create_device(body: DeviceIn, user=Depends(owner), db=Depends(get_db, scope='function')):
    return device_json(db, create_inventory_device(db, user, body))


@router.patch('/devices/{device_id}')
def update_device(device_id: UUID, body: DevicePatch, user=Depends(owner), db=Depends(get_db, scope='function')):
    d = entity(db, Device, device_id, user, True)
    now = utcnow()
    if not body.enabled and db.scalar(
        select(Assignment.id).where(Assignment.device_id == d.id, or_(Assignment.valid_to.is_(None), Assignment.valid_to > now)).limit(1)
    ):
        raise HTTPException(409, 'Desvincula el collar del bovino antes de retirarlo')
    before = {'enabled': d.enabled}
    d.enabled = body.enabled
    if not d.enabled:
        for e in db.scalars(
            select(Event).where(Event.device_id == d.id, Event.type == 'communication_timeout', Event.condition == 'active').with_for_update()
        ).all():
            e.condition = 'resolved'
            e.resolved_at = utcnow()
            e.detail = {**e.detail, 'resolution': 'Retiro explícito: comunicación deja de ser esperada'}
    db.flush()
    append_audit(db, user.farm_id, user.id, 'device', d.id, 'set_enabled', before, {'enabled': d.enabled})
    return device_json(db, d)


@router.delete('/devices/{device_id}', status_code=204)
def delete_device(device_id: UUID, user=Depends(owner), db=Depends(get_db, scope='function')):
    hardware_id = db.scalar(select(Device.hardware_id).where(Device.id == device_id, Device.farm_id == user.farm_id))
    if hardware_id is None:
        raise HTTPException(403, OUTSIDE_FARM)
    lock_device_identity(db, hardware_id)
    device = entity(db, Device, device_id, user, True)
    delete_inventory_device(db, user, device)


@router.post('/assignments/{assignment_id}/close')
def close_assignment(
    assignment_id: UUID,
    body: AssignmentClose | None = None,
    user=Depends(owner),
    db=Depends(get_db, scope='function'),
):
    target = db.execute(select(Assignment.animal_id, Assignment.device_id).where(Assignment.id == assignment_id, Assignment.farm_id == user.farm_id)).one_or_none()
    if target is None:
        raise HTTPException(403, OUTSIDE_FARM)
    entity(db, Animal, target.animal_id, user, True, no_key_update=True)
    entity(db, Device, target.device_id, user, True)
    assignment = entity(db, Assignment, assignment_id, user, True)
    now = utcnow()
    at = (body.effective_at if body else None) or now
    if at > now:
        raise HTTPException(422, 'Vigencia futura no admitida')
    if assignment.valid_from > now or (assignment.valid_to is not None and assignment.valid_to <= now):
        raise HTTPException(409, 'La asociación ya no está vigente. Actualiza la ficha del collar')
    end_collar_assignment(db, assignment, user, at)
    clear_animal_monitoring(db, assignment.animal_id)
    db.flush()
    return {
        'id': assignment.id,
        'animal_id': assignment.animal_id,
        'device_id': assignment.device_id,
        'valid_from': assignment.valid_from,
        'valid_to': assignment.valid_to,
    }


@router.post('/assignments', status_code=201)
def assign(body: AssignmentIn, user=Depends(owner), db=Depends(get_db, scope='function')):
    a = entity(db, Animal, body.animal_id, user, True)
    device = entity(db, Device, body.device_id, user, True)
    if not a.enabled or not device.enabled:
        raise HTTPException(422, 'Animal y dispositivo deben estar habilitados')
    at = valid_effective(body.effective_at)
    existing = db.scalars(
        select(Assignment)
        .where(or_(Assignment.animal_id == a.id, Assignment.device_id == device.id), or_(Assignment.valid_to.is_(None), Assignment.valid_to > at))
        .with_for_update()
    ).all()
    if existing and not body.replace:
        raise HTTPException(409, 'Asociación existente; cierre explícito requerido')
    affected_animals = {a.id}
    for old in existing:
        end_collar_assignment(db, old, user, at)
        affected_animals.add(old.animal_id)
    db.flush()
    holding = active_holding(db, a.id, user.farm_id)
    row = Assignment(
        id=uuid4(), farm_id=user.farm_id, animal_id=a.id, animal_holding_id=holding['id'],
        device_id=device.id, assigned_by=user.id, valid_from=at,
    )
    db.add(row)
    for animal_id in sorted(affected_animals, key=str):
        clear_animal_monitoring(db, animal_id)
    db.flush()
    append_audit(db, user.farm_id, user.id, 'assignment', row.id, 'create', after={'animal_id': str(a.id), 'device_id': str(device.id), 'valid_from': at.isoformat()})
    return {'id': row.id, 'animal_id': a.id, 'device_id': device.id, 'valid_from': at, 'valid_to': None}
