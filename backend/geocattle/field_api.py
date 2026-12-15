"""Rutas de sectores, geocercas, pastoreo, alertas y configuración de reglas (/api/v1)."""
import json
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select

from .db import get_db
from .domain import append_audit, at_time, reset_pasture_monitoring
from .farm_access import OUTSIDE_FARM, entity, farm_scope, operator, owner
from .legacy_serializers import events_json, fence_json, fences_json, settings_json, settings_response, valid_effective
from .models import Animal, Assignment, Device, DeviceConfig, Event, EventAction, Geofence, GeofenceSector, PastureAssignment, RuleSettings, Sector, utcnow
from .schemas import ActionIn, ConfigIn, GeofenceIn, PastureIn, SectorIn, SectorPatch, SettingsIn
from .security import current_user
from .settings import settings
from .v3_schemas import active_holding

router = APIRouter(prefix='/api/v1')


@router.get('/sectors')
def sectors(user=Depends(current_user), db=Depends(get_db, scope='function')):
    items = db.scalars(select(Sector).where(Sector.farm_id == user.farm_id).order_by(Sector.name)).all()
    return {'items': [{'id': s.id, 'name': s.name, 'land_use': s.land_use, 'description': s.description, 'active': s.active} for s in items], 'total': len(items)}


@router.post('/sectors', status_code=201)
def create_sector(body: SectorIn, user=Depends(owner), db=Depends(get_db, scope='function')):
    farm_id = farm_scope(user)
    s = Sector(id=uuid4(), farm_id=farm_id, **body.model_dump())
    db.add(s)
    db.flush()
    append_audit(db, farm_id, user.id, 'sector', s.id, 'create', after={'name': s.name})
    return {'id': s.id, 'name': s.name}


@router.patch('/sectors/{ident}')
def patch_sector(ident: UUID, body: SectorPatch, user=Depends(owner), db=Depends(get_db, scope='function')):
    sector = entity(db, Sector, ident, user, True)
    changes = body.model_dump(exclude_unset=True)
    if 'usage' in changes:
        if 'land_use' in changes and changes['usage'] != changes['land_use']:
            raise HTTPException(422, 'Uso inconsistente')
        changes['land_use'] = changes.pop('usage')
    if changes.get('active') is False and db.scalar(select(Geofence).where(Geofence.sector_id == ident, Geofence.active)):
        raise HTTPException(409, 'Desactiva/reasigna la geocerca antes de retirar el sector')
    for key, value in changes.items():
        if key in ('name', 'land_use', 'active') and value is None:
            raise HTTPException(422, 'Campo obligatorio no puede ser nulo')
        setattr(sector, key, value)
    append_audit(db, user.farm_id, user.id, 'sector', ident, 'update', after=changes)
    return {'id': sector.id, 'name': sector.name, 'land_use': sector.land_use, 'description': sector.description, 'active': sector.active}


@router.get('/geofences')
def fences(user=Depends(current_user), db=Depends(get_db, scope='function')):
    items = db.scalars(select(Geofence).where(Geofence.farm_id == user.farm_id).order_by(Geofence.sector_id, Geofence.version.desc())).all()
    return {'items': fences_json(db, items), 'total': len(items)}


@router.post('/geofences', status_code=201)
def create_fence(body: GeofenceIn, user=Depends(owner), db=Depends(get_db, scope='function')):
    ids = body.sector_ids or [body.sector_id]
    selected = {sid: entity(db, Sector, sid, user, True) for sid in sorted(ids, key=str)}
    if any(not sector.active for sector in selected.values()):
        raise HTTPException(409, 'Seleccione sectores activos')
    if not body.confirm_impact:
        raise HTTPException(422, 'Debe confirmar el impacto en asignaciones vigentes')
    old = None
    if body.geofence_key:
        old = db.scalar(select(Geofence).where(Geofence.geofence_key == body.geofence_key, Geofence.farm_id == user.farm_id, Geofence.active).with_for_update())
        if old is None:
            raise HTTPException(403, OUTSIDE_FARM)
    elif body.expected_version:
        # Compatibilidad con clientes anteriores solo si hay una geocerca activa inequívoca.
        candidates = db.scalars(select(Geofence).where(Geofence.sector_id == ids[0], Geofence.farm_id == user.farm_id, Geofence.active).with_for_update()).all()
        if len(candidates) != 1:
            raise HTTPException(409, 'Seleccione la identidad de la geocerca que desea editar')
        old = candidates[0]
    if (old.version if old else 0) != body.expected_version:
        raise HTTPException(409, 'Versión obsoleta; recargue la geocerca')
    primary = body.sector_id or (old.sector_id if old and old.sector_id in ids else ids[0])
    zones = db.scalars(select(PastureAssignment).where(PastureAssignment.geofence_id == old.id, PastureAssignment.valid_to.is_(None)).with_for_update()).all() if old else []
    if zones and primary != old.sector_id:
        raise HTTPException(409, 'Transfiera las asignaciones de pastoreo antes de cambiar el sector principal')
    encoded = json.dumps(body.geometry)
    if not db.scalar(select(func.ST_IsValid(func.ST_SetSRID(func.ST_GeomFromGeoJSON(encoded), 4326)))):
        raise HTTPException(422, 'Polígono inválido: intersección o anillo inválido')
    now = utcnow()
    if old:
        old.active = False
        old.valid_to = now
        db.flush()
    g = Geofence(
        id=uuid4(), geofence_key=old.geofence_key if old else uuid4(), farm_id=user.farm_id, sector_id=primary,
        name=body.name, version=body.expected_version + 1,
        geometry=func.ST_SetSRID(func.ST_GeomFromGeoJSON(encoded), 4326),
        active=True, created_at=now, created_by=user.id,
    )
    db.add(g)
    db.flush()
    db.add_all([GeofenceSector(geofence_id=g.id, sector_id=sid, farm_id=user.farm_id) for sid in ids])
    db.flush()
    for zone in zones:
        zone.valid_to = now
        db.flush()
        db.add(PastureAssignment(farm_id=user.farm_id, animal_id=zone.animal_id, animal_holding_id=zone.animal_holding_id, assigned_by=user.id, geofence_id=g.id, valid_from=now))
        reset_pasture_monitoring(db, zone.animal_id, user.farm_id, g.id, user.id, now)
    append_audit(
        db, user.farm_id, user.id, 'geofence', g.id, 'version_create',
        after={
            'geofence_key': str(g.geofence_key),
            'sector_ids': [str(sid) for sid in ids],
            'version': g.version,
            'geometry': body.geometry,
            'previous_id': str(old.id) if old else None,
        },
    )
    return fence_json(db, g)


@router.post('/pasture-assignments', status_code=201)
def assign_pasture(body: PastureIn, user=Depends(owner), db=Depends(get_db, scope='function')):
    a = entity(db, Animal, body.animal_id, user, True, no_key_update=True)
    g = entity(db, Geofence, body.geofence_id, user, True)
    if not g.active:
        raise HTTPException(409, 'Seleccione la versión activa de la geocerca')
    if not db.get(Sector, g.sector_id).active:
        raise HTTPException(409, 'Seleccione un sector activo')
    if not a.enabled:
        raise HTTPException(409, 'El animal debe estar habilitado para asignarle pastoreo')
    at = valid_effective(body.effective_at)
    if at < g.created_at:
        raise HTTPException(422, 'Asignación precede a la versión de geocerca')
    if body.expected_device_id is not None and not db.scalar(
        select(Assignment.id).where(Assignment.animal_id == a.id, Assignment.device_id == body.expected_device_id, at_time(Assignment, utcnow()))
    ):
        raise HTTPException(409, 'El collar ya no está asociado a ese animal. Revisa el traslado')
    old = db.scalar(select(PastureAssignment).where(PastureAssignment.animal_id == a.id, PastureAssignment.valid_to.is_(None)).with_for_update())
    if old and old.geofence_id == g.id and body.effective_at is None:
        return {'id': old.id, 'animal_id': a.id, 'geofence_id': g.id, 'valid_from': old.valid_from, 'valid_to': None}
    if 'expected_pasture_id' in body.model_fields_set and body.expected_pasture_id != (old.id if old else None):
        raise HTTPException(409, 'La zona vigente cambió. Revisa el traslado y vuelve a confirmarlo')
    if old:
        if old.valid_from >= at:
            raise HTTPException(409, 'Inicio debe ser posterior al previo')
        old.valid_to = at
        db.flush()
        append_audit(db, user.farm_id, user.id, 'pasture_assignment', old.id, 'close', after={'valid_to': at.isoformat()})
    holding = active_holding(db, a.id, user.farm_id)
    row = PastureAssignment(id=uuid4(), farm_id=user.farm_id, animal_id=a.id, animal_holding_id=holding['id'], geofence_id=g.id, assigned_by=user.id, valid_from=at)
    db.add(row)
    a.sector_id = g.sector_id
    reset_pasture_monitoring(db, a.id, user.farm_id, g.id, user.id, at)
    db.flush()
    append_audit(db, user.farm_id, user.id, 'pasture_assignment', row.id, 'create', after={'animal_id': str(a.id), 'geofence_id': str(g.id), 'valid_from': at.isoformat()})
    return {'id': row.id, 'animal_id': a.id, 'geofence_id': g.id, 'valid_from': at, 'valid_to': None}


@router.get('/events')
def events(
    condition: Literal['active', 'resolved'] | None = None,
    attention: Literal['pending', 'acknowledged', 'in_review', 'concluded'] | None = None,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    user=Depends(current_user),
    db=Depends(get_db, scope='function'),
):
    query = select(Event).where(Event.farm_id == user.farm_id)
    if condition:
        query = query.where(Event.condition == condition)
    if attention:
        query = query.where(Event.attention == attention)
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    return {'items': events_json(db, db.scalars(query.order_by(Event.opened_at.desc()).limit(limit).offset(offset)).all()), 'total': total}


@router.post('/events/{event_id}/actions')
def action(event_id: UUID, body: ActionIn, user=Depends(operator), db=Depends(get_db, scope='function')):
    e = entity(db, Event, event_id, user, True)
    before = {'attention': e.attention, 'condition': e.condition}
    e.attention = {'acknowledge': 'acknowledged', 'review': 'in_review', 'conclude': 'concluded', 'reopen': 'pending'}[body.action]
    db.add(EventAction(event_id=e.id, actor_id=user.id, action=body.action, note=body.note))
    append_audit(db, user.farm_id, user.id, 'event', e.id, body.action, before, {'attention': e.attention, 'condition': e.condition, 'note': body.note})
    db.flush()
    return events_json(db, [e])[0]


@router.post('/devices/{device_id}/config', status_code=201)
def config(device_id: UUID, body: ConfigIn, user=Depends(owner), db=Depends(get_db, scope='function')):
    d = entity(db, Device, device_id, user, True)
    if not d.enabled:
        raise HTTPException(422, 'Dispositivo deshabilitado')
    last = db.scalar(select(func.max(DeviceConfig.version)).where(DeviceConfig.device_id == d.id)) or d.config_version
    if body.expected_version != d.config_version:
        raise HTTPException(409, 'Versión aplicada de configuración obsoleta')
    if db.scalar(select(DeviceConfig).where(DeviceConfig.device_id == d.id, DeviceConfig.status.in_(['requested', 'sent']))):
        raise HTTPException(409, 'Ya existe una configuración pendiente')
    c = DeviceConfig(id=uuid4(), device_id=d.id, version=last + 1, interval_seconds=body.interval_seconds, status='requested')
    db.add(c)
    db.flush()
    append_audit(db, user.farm_id, user.id, 'device_config', c.id, 'requested', after={'version': c.version, 'interval_seconds': c.interval_seconds})
    return {'id': c.id, 'version': c.version, 'interval_seconds': c.interval_seconds, 'status': c.status, 'requested_at': c.requested_at}


@router.get('/settings')
def get_settings(user=Depends(current_user), db=Depends(get_db, scope='function')):
    if not user.farm_id:
        raise HTTPException(409, 'Selecciona un predio autorizado para consultar las reglas')
    r = db.get(RuleSettings, user.farm_id)
    if not r:
        raise HTTPException(503, 'Reglas no inicializadas')
    return settings_response(r, user)


@router.put('/settings')
def update_settings(body: SettingsIn, user=Depends(owner), db=Depends(get_db, scope='function')):
    if not user.farm_id:
        raise HTTPException(409, 'Selecciona un predio autorizado para configurar las reglas')
    r = db.get(RuleSettings, user.farm_id, with_for_update=True)
    if not r:
        raise HTTPException(503, 'Reglas no inicializadas')
    if r.version != body.expected_version:
        raise HTTPException(409, 'Versión de reglas obsoleta')
    cfg = settings()
    if (body.temperature_enabled and not cfg.temperature_rule_allowed) or (body.activity_enabled and not cfg.activity_rule_allowed):
        raise HTTPException(422, 'Sensores preventivos requieren validación de campo PREVENTIVE_RULES_VALIDATED')
    before = settings_json(r)
    for k, v in body.model_dump(exclude={'expected_version'}).items():
        setattr(r, k, v)
    r.version += 1
    disabled_types = [
        kind for enabled, kind in ((r.temperature_enabled, 'high_surface_temperature'), (r.activity_enabled, 'low_activity')) if not enabled
    ]
    if disabled_types:
        now = utcnow()
        active_events = db.scalars(
            select(Event).where(Event.farm_id == user.farm_id, Event.condition == 'active', Event.type.in_(disabled_types)).with_for_update()
        ).all()
        for event in active_events:
            event.condition = 'resolved'
            event.resolved_at = max(now, event.opened_at)
            event.detail = {
                **event.detail,
                'resolution_reason': 'rule_disabled',
                'resolution': 'Regla desactivada en el predio',
                'resolved_by_rule_version': r.version,
            }
            append_audit(db, user.farm_id, user.id, 'event', event.id, 'resolved', after={'condition': 'resolved', 'reason': 'rule_disabled', 'rule_version': r.version})
    db.flush()
    append_audit(db, user.farm_id, user.id, 'rule_settings', user.farm_id, 'update', before, settings_json(r))
    return settings_response(r, user)
