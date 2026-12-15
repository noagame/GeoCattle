"""Serializadores heredados V1/V2 y utilidades compartidas para animales, geocercas y eventos."""
import json
from collections import defaultdict
from datetime import timedelta

from fastapi import HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.orm import aliased

from .change_requests import REMOVED_STATUSES
from .domain import at_time, freshness
from .farm_access import can
from .farm_telemetry import READING_KEYS
from .models import (
    Animal,
    AnimalState,
    Assignment,
    Device,
    Event,
    EventAction,
    Geofence,
    GeofenceSector,
    Sector,
    Telemetry,
    utcnow,
)
from .settings import settings


def telemetry_json(t):
    if t is None:
        return None
    keys = [*READING_KEYS, 'config_version']
    return {k: getattr(t, k) for k in keys}


def events_json(db, events):
    if not events:
        return []
    ids = [event.id for event in events]
    position = aliased(Telemetry)
    sample = aliased(Telemetry)
    rows = db.execute(
        select(
            Event.id, Animal.name, Animal.diio, Device.name, Device.hardware_id,
            Geofence.name, Geofence.version, sample, position,
        )
        .select_from(Event)
        .join(Device, Device.id == Event.device_id)
        .outerjoin(Animal, Animal.id == Event.animal_id)
        .outerjoin(Geofence, Geofence.id == Event.geofence_id)
        .outerjoin(sample, sample.id == Event.telemetry_id)
        .outerjoin(position, position.id == Event.last_position_id)
        .where(Event.id.in_(ids))
    )
    evidence = {row[0]: row[1:] for row in rows}
    actions = defaultdict(list)
    for act in db.scalars(select(EventAction).where(EventAction.event_id.in_(ids)).order_by(EventAction.at)):
        actions[act.event_id].append(
            {'id': act.id, 'actor_id': act.actor_id, 'action': act.action, 'at': act.at, 'note': act.note}
        )

    result = []
    for event in events:
        animal_name, diio, device_name, hardware_id, fence_name, fence_version, reading, fix = evidence[event.id]
        # Usa la posición persistida al detectar la alerta aunque luego existan posiciones más recientes.
        location = None
        if fix and fix.farm_id == event.farm_id and fix.device_id == event.device_id and fix.animal_id == event.animal_id and fix.gnss_valid:
            location = {
                'telemetry': telemetry_json(fix),
                'hardware_id': hardware_id,
                'age_at_detection_seconds': max(0, (event.opened_at - fix.observed_at).total_seconds()),
            }
        reading_data = telemetry_json(reading)
        result.append(
            {
                'last_known_position': location,
                'id': event.id,
                'animal_id': event.animal_id,
                'animal_name': animal_name,
                'diio': diio,
                'device_id': event.device_id,
                'device_name': device_name,
                'telemetry_id': event.telemetry_id,
                'geofence_id': event.geofence_id,
                'telemetry': reading_data,
                'evidence': reading_data,
                'geofence_name': fence_name,
                'geofence_version': fence_version,
                'type': event.type,
                'severity': event.severity,
                'condition': event.condition,
                'attention': event.attention,
                'opened_at': event.opened_at,
                'resolved_at': event.resolved_at,
                'detail': event.detail,
                'actions': actions[event.id],
            }
        )
    return result


def animals_json(db, animals):
    if not animals:
        return []
    now = utcnow()
    ids = [animal.id for animal in animals]
    alerts = (
        select(Event.animal_id, func.count().label('total'), func.bool_or(Event.severity == 'critical').label('critical'))
        .where(Event.animal_id.in_(ids), Event.condition == 'active')
        .group_by(Event.animal_id)
        .subquery()
    )
    latest = aliased(Telemetry)
    position = aliased(Telemetry)
    rows = db.execute(
        select(Animal.id, AnimalState, Device, latest, position, Sector.name, alerts.c.total, alerts.c.critical)
        .select_from(Animal)
        .outerjoin(AnimalState, AnimalState.animal_id == Animal.id)
        .outerjoin(Assignment, (Assignment.animal_id == Animal.id) & at_time(Assignment, now))
        .outerjoin(Device, Device.id == Assignment.device_id)
        .outerjoin(latest, latest.id == AnimalState.telemetry_id)
        .outerjoin(position, position.id == AnimalState.position_telemetry_id)
        .outerjoin(Sector, Sector.id == Animal.sector_id)
        .outerjoin(alerts, alerts.c.animal_id == Animal.id)
        .where(Animal.id.in_(ids))
    )
    snapshots = {row[0]: row[1:] for row in rows}
    removed = [animal.id for animal in animals if animal.status in REMOVED_STATUSES]
    removed_at = (
        dict(
            db.execute(
                text(
                    """SELECT r.animal_id,max(p.created_at) FROM change_requests r
        JOIN change_applications p ON p.request_id=r.id
        WHERE r.action='animal_status' AND r.animal_id=ANY(:ids) GROUP BY r.animal_id"""
                ),
                {'ids': removed},
            ).all()
        )
        if removed
        else {}
    )

    result = []
    for animal in animals:
        state, device, reading, fix, sector_name, active_count, critical = snapshots[animal.id]
        position_status, communication = freshness(
            fix.observed_at if fix else None,
            device.last_received_at if device else None,
            device.interval_seconds if device else 300,
            now,
        )
        if device is None or not device.enabled or not animal.enabled:
            communication = 'unknown'
        geofence_status = state.geofence_status if state else 'unknown'
        if critical:
            status = 'critical'
        elif active_count:
            status = 'warning'
        elif position_status != 'fresh' or communication != 'recent' or not reading or not reading.gnss_valid or geofence_status == 'unknown':
            status = 'unknown'
        else:
            status = 'normal'
        result.append(
            {
                'id': animal.id,
                'diio': animal.diio,
                'name': animal.name,
                'orientation': animal.orientation,
                'version': animal.version,
                'vital_status': animal.status,
                'removed_at': removed_at.get(animal.id),
                'breed': animal.breed,
                'color': animal.color,
                'sex': animal.sex,
                'birth_date': animal.birth_date,
                'enabled': animal.enabled,
                'sector_id': animal.sector_id,
                'sector_name': sector_name,
                'device_id': device.id if device else None,
                'device_name': device.name if device else None,
                'status': status,
                'position_status': position_status,
                'communication_status': communication,
                'geofence_status': geofence_status,
                'last_telemetry': telemetry_json(reading),
                'last_position': telemetry_json(fix),
                'position_age_seconds': max(0, (now - fix.observed_at).total_seconds()) if fix else None,
                'active_events': active_count or 0,
            }
        )
    return result


def fences_json(db, fences):
    if not fences:
        return []
    # Resuelve geometrías y sectores en dos lotes para evitar N+1 en listas de geocercas.
    ids = [g.id for g in fences]
    geometries = dict(
        db.execute(select(Geofence.id, func.ST_AsGeoJSON(Geofence.geometry)).where(Geofence.id.in_(ids))).all()
    )
    sectors_by_fence = defaultdict(set)
    for fence_id, sector_id in db.execute(
        select(GeofenceSector.geofence_id, GeofenceSector.sector_id).where(GeofenceSector.geofence_id.in_(ids))
    ):
        sectors_by_fence[fence_id].add(sector_id)
    return [
        {
            'id': g.id,
            'geofence_key': g.geofence_key,
            'sector_ids': sorted(sectors_by_fence[g.id] | {g.sector_id}, key=str),
            'sector_id': g.sector_id,
            'name': g.name,
            'version': g.version,
            'active': g.active,
            'geometry': json.loads(geometries[g.id]),
            'created_at': g.created_at,
        }
        for g in fences
    ]


def fence_json(db, g):
    return fences_json(db, [g])[0]


def settings_json(r):
    return {
        k: getattr(r, k)
        for k in [
            'version',
            'battery_low_mv',
            'temperature_high_c',
            'activity_low_threshold',
            'activity_window_minutes',
            'proximity_meters',
            'temperature_enabled',
            'activity_enabled',
            'proximity_enabled',
        ]
    }


def valid_effective(t):
    now = utcnow()
    t = t or now
    if t > now + timedelta(seconds=5):
        raise HTTPException(422, 'Vigencia futura no admitida en esta versión')
    return t


def escape_like(value: str) -> str:
    return value.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')


def settings_response(r, user):
    config = settings()
    return {
        **settings_json(r),
        'capabilities': {
            'can_edit': bool(config.mirror_mode != 'replica' and user.farm_id and can(user, 'farm.manage')),
            'environment': config.app_env,
            'preventive_rules_validated': config.preventive_rules_validated,
            'preventive_rules_allowed': config.preventive_rules_allowed,
            'temperature_rule_allowed': config.temperature_rule_allowed,
            'activity_rule_allowed': config.activity_rule_allowed,
        },
    }
