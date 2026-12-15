"""Rutas de auditoría, notificaciones, telemetría, reportes, simulación y mantenimiento (/api/v1)."""
from collections import defaultdict
from datetime import date, datetime
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from sqlalchemy import func, select

from .db import get_db
from .domain import append_audit, ingest
from .farm_access import active_farm, can, entity, farm_scope, owner
from .farm_period import check_instants, day_bounds
from .legacy_serializers import valid_effective
from .mirror_reads import replica_read_ids
from .models import Animal, Audit, Device, Event, Maintenance, Notification, NotificationAttempt, Telemetry, User, utcnow
from .report_exports import CsvDelimiter, ExportFormat, export_response
from .schemas import MaintenanceIn, ScenarioIn, TelemetryIn
from .security import current_user, service_auth
from .settings import settings

router = APIRouter(prefix='/api/v1')


@router.get('/audit')
def audit(limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0), user=Depends(owner), db=Depends(get_db, scope='function')):
    farm_id = farm_scope(user)
    query = select(Audit).where(Audit.farm_id == farm_id)
    if not can(user, 'audit.platform'):
        query = query.where(Audit.object_type != 'account_request', Audit.action != 'account_closure_requested')
    return {
        'items': [
            {k: getattr(a, k) for k in ['id', 'actor_id', 'object_type', 'object_id', 'action', 'at', 'before', 'after']}
            for a in db.scalars(query.order_by(Audit.at.desc()).limit(limit).offset(offset)).all()
        ],
        'total': db.scalar(select(func.count()).select_from(query.subquery())),
    }


@router.get('/notifications')
def notifications(user=Depends(current_user), db=Depends(get_db, scope='function')):
    notice_rows = db.scalars(
        select(Notification).join(Event).where(Event.farm_id == user.farm_id).order_by(Notification.created_at.desc()).limit(500)
    ).all()
    notice_ids = [notice.id for notice in notice_rows]
    read_ids = replica_read_ids(db, user.id, notice_ids)
    attempts_by_notice = defaultdict(list)
    if notice_ids:
        for attempt in db.scalars(
            select(NotificationAttempt)
            .where(NotificationAttempt.notification_id.in_(notice_ids))
            .order_by(NotificationAttempt.notification_id, NotificationAttempt.attempt)
        ):
            attempts_by_notice[attempt.notification_id].append(
                {k: getattr(attempt, k) for k in ('attempt', 'at', 'status', 'provider_id', 'error')}
            )
    total = db.scalar(select(func.count()).select_from(Notification).join(Event).where(Event.farm_id == user.farm_id))
    return {
        'items': [
            {
                'id': n.id,
                'event_id': n.event_id,
                'channel': n.channel,
                'status': 'read' if n.id in read_ids else n.status,
                'created_at': n.created_at,
                'attempts': attempts_by_notice[n.id],
            }
            for n in notice_rows
        ],
        'total': total,
    }


@router.post('/telemetry', dependencies=[Depends(service_auth)], status_code=201)
@router.post('/ingest/telemetry', dependencies=[Depends(service_auth)], status_code=201)
def telemetry(
    body: TelemetryIn,
    db=Depends(get_db, scope='function'),
    farm_id: UUID | None = Header(default=None, alias='X-Farm-ID'),
):
    if settings().app_env == 'production':
        raise HTTPException(403, 'En producción la T3 entrega en /api/v1/ingest/receiver-batch')
    return ingest(db, body, detect_candidates=True, capture_farm_id=farm_id)


@router.get('/reports/telemetry.{format}')
def export_history(
    format: ExportFormat,
    start: datetime | None = None,
    end: datetime | None = None,
    animal_id: UUID | None = None,
    day: date | None = None,
    hardware_id: str | None = None,
    delimiter: CsvDelimiter = 'comma',
    user=Depends(current_user),
    db=Depends(get_db, scope='function'),
):
    # Consulta dinámica para respetar parches de pruebas sobre geocattle.main.EXPORT_LIMIT.
    from . import main as _main

    export_limit = _main.EXPORT_LIMIT
    farm = active_farm(db, user)
    if day is not None:
        if start is not None or end is not None or day == date.max:
            raise HTTPException(422, 'Selecciona un día válido o un intervalo, no ambos')
        start, end = day_bounds(day, farm.timezone)
    check_instants(start, end)
    if animal_id:
        entity(db, Animal, animal_id, user)
    keys = (
        'animal_id', 'device_id', 'observed_at', 'received_at', 'longitude', 'latitude',
        'gnss_valid', 'surface_temperature_c', 'activity_index', 'battery_mv', 'source',
    )
    statement = select(*(getattr(Telemetry, key) for key in keys)).where(Telemetry.farm_id == farm.id)
    if start:
        statement = statement.where(Telemetry.observed_at >= start)
    if end:
        statement = statement.where(Telemetry.observed_at < end)
    if animal_id:
        statement = statement.where(Telemetry.animal_id == animal_id)
    if hardware_id:
        statement = statement.where(
            Telemetry.device_id.in_(select(Device.id).where(Device.farm_id == farm.id, Device.hardware_id == hardware_id))
        )
    zone = ZoneInfo(farm.timezone)
    metadata = [
        ('Predio', farm.name), ('ID del predio', farm.id), ('Zona horaria', farm.timezone),
        ('Generado', utcnow()), ('Período', day or ('Intervalo' if start or end else 'Todo el historial')),
        ('Desde (inclusive)', start or 'Sin límite'), ('Hasta (exclusivo)', end or 'Sin límite'),
        ('Bovino (ID)', animal_id or 'Todos'), ('Collar', hardware_id or 'Todos'),
        ('Máximo de filas', export_limit),
    ]
    filename = 'geocattle-telemetria'
    if day:
        filename += f'-{day}'
    elif start or end:
        first = start.astimezone(zone).date() if start else 'sin-inicio'
        last = end.astimezone(zone).date() if end else 'sin-fin'
        filename += f'-{first}_{last}'
    columns, formats = keys, None
    if format == 'xlsx':
        # El libro es para personas: DIIO, bovino y collar en vez de identificadores internos.
        columns = (
            'DIIO', 'Bovino', 'Collar', 'Observado', 'Recibido', 'Latitud', 'Longitud',
            'Posición GPS válida', 'Temperatura superficial (°C)', 'Índice de actividad', 'Batería (mV)', 'Origen',
        )
        formats = {5: '0.000000', 6: '0.000000', 8: '0.0', 9: '0.000', 10: '0'}
        statement = (
            select(
                Animal.diio, Animal.name, Device.hardware_id, Telemetry.observed_at, Telemetry.received_at,
                Telemetry.latitude, Telemetry.longitude, Telemetry.gnss_valid, Telemetry.surface_temperature_c,
                Telemetry.activity_index, Telemetry.battery_mv, Telemetry.source,
            )
            .select_from(Telemetry)
            .join(Device, Device.id == Telemetry.device_id)
            .outerjoin(Animal, Animal.id == Telemetry.animal_id)
            .where(Telemetry.id.in_(statement.with_only_columns(Telemetry.id)))
        )
    statement = statement.order_by(Telemetry.observed_at, Telemetry.id).limit(export_limit)
    sources = {'academic': 'Collar del prototipo', 'lorawan': 'LoRaWAN', 'sim': 'Simulado'}
    with db.execute(statement.execution_options(yield_per=1000)) as result:
        rows = result if format != 'xlsx' else ((*row[:-1], sources.get(row[-1], row[-1])) for row in result)
        return export_response(
            columns, rows, format=format, filename=filename, title='Telemetría', zone=zone,
            metadata=metadata, delimiter=delimiter, legacy_telemetry=True,
            headers={'X-Export-Limit': str(export_limit)}, formats=formats,
        )


@router.get('/reports')
def report(start: datetime | None = None, end: datetime | None = None, user=Depends(current_user), db=Depends(get_db, scope='function')):
    check_instants(start, end)
    query = select(Telemetry).where(Telemetry.farm_id == user.farm_id)
    if start:
        query = query.where(Telemetry.observed_at >= start)
    if end:
        query = query.where(Telemetry.observed_at < end)
    data = query.subquery()
    return {
        'start': start,
        'end': end,
        'telemetry_count': db.scalar(select(func.count()).select_from(data)),
        'valid_positions': db.scalar(select(func.count()).select_from(data).where(data.c.gnss_valid)),
        'simulated_samples': db.scalar(select(func.count()).select_from(data).where(data.c.source == 'sim')),
        'surface_temperature_label': 'Temperatura superficial, no diagnóstica',
        'retention': 'No hay borrado automático; ventana disponible depende de las capturas existentes',
    }


@router.post('/simulation/scenarios')
def simulation(body: ScenarioIn, user=Depends(owner), db=Depends(get_db, scope='function')):
    if settings().app_env != 'simulation' or not settings().simulation_enabled:
        raise HTTPException(403, 'Sólo ambiente de simulación aislado')
    from .simulation import run_scenario

    return run_scenario(db, user, body)


@router.get('/maintenance')
def maintenance(
    device_id: UUID | None = None,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    user=Depends(current_user),
    db=Depends(get_db, scope='function'),
):
    base = select(Maintenance).where(Maintenance.farm_id == user.farm_id)
    query = (
        select(Maintenance, Device.name, User.username)
        .join(Device, Device.id == Maintenance.device_id)
        .join(User, User.id == Maintenance.responsible_id)
        .where(Maintenance.farm_id == user.farm_id)
    )
    if device_id:
        entity(db, Device, device_id, user)
        base = base.where(Maintenance.device_id == device_id)
        query = query.where(Maintenance.device_id == device_id)
    rows = db.execute(query.order_by(Maintenance.at.desc()).limit(limit).offset(offset)).all()
    total = db.scalar(select(func.count()).select_from(base.subquery()))
    return {
        'items': [
            {
                'id': m.id, 'device_id': m.device_id, 'device_name': device_name,
                'battery_id': m.battery_id, 'kind': m.kind, 'at': m.at,
                'responsible_id': m.responsible_id, 'responsible_name': responsible_name, 'result': m.result,
            }
            for m, device_name, responsible_name in rows
        ],
        'total': total,
    }


@router.post('/maintenance', status_code=201)
def create_maintenance(body: MaintenanceIn, user=Depends(owner), db=Depends(get_db, scope='function')):
    d = entity(db, Device, body.device_id, user)
    at = valid_effective(body.at)
    m = Maintenance(
        id=uuid4(), farm_id=user.farm_id, device_id=d.id, battery_id=body.battery_id,
        kind=body.kind, at=at, responsible_id=user.id, result=body.result,
    )
    db.add(m)
    db.flush()
    append_audit(db, user.farm_id, user.id, 'maintenance', m.id, 'create', after=body.model_dump(mode='json'))
    return {
        'id': m.id, 'device_id': d.id, 'device_name': d.name, 'battery_id': m.battery_id,
        'kind': m.kind, 'at': m.at, 'responsible_id': user.id, 'responsible_name': user.username, 'result': m.result,
    }
