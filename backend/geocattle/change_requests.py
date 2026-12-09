"""Decisiones y escrituras propuestas para solicitudes de cambio, sin acceso a datos."""
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Literal
from uuid import UUID

from pydantic import Field, ValidationError, model_validator

from .farm_access import WORKER_HEALTH_EVENTS, can, change_action_allowed
from .schemas import Strict


class TechnicalPayload(Strict):
    breed: str | None = Field(default=None, max_length=100)
    color: str | None = Field(default=None, max_length=100)
    sex: Literal['female', 'male', 'unknown'] | None = None
    birth_date: date | None = None
    weight_kg: float | None = Field(default=None, gt=0, le=3000)
    height_cm: float | None = Field(default=None, gt=0, le=300)


# Motivos que sacan al bovino del rebaño activo sin borrar su registro.
REMOVED_STATUSES = ('dead', 'slaughtered', 'retired', 'sold', 'stolen')


class StatusPayload(Strict):
    status: Literal['active', 'missing', 'dead', 'slaughtered', 'retired', 'sold', 'stolen']


class ReportPayload(Strict):
    description: str = Field(min_length=1, max_length=5000)


class BatteryPayload(Strict):
    battery_id: str | None = Field(default=None, max_length=120)
    result: str = Field(min_length=1, max_length=3000)


class TreatmentPayload(Strict):
    product_name: str = Field(min_length=1, max_length=200)
    dose_value: float = Field(gt=0, le=100000)
    dose_unit: str = Field(min_length=1, max_length=40)
    route: str = Field(min_length=1, max_length=80)
    administered_at: datetime | None = None
    withdrawal_meat_until: date | None = None
    withdrawal_milk_until: date | None = None
    product_registration: str | None = None
    batch_number: str | None = None
    withdrawal_basis: str | None = None


class HealthPayload(Strict):
    event_type: Literal['examination', 'vaccination', 'antibiotic', 'pathology', 'diagnosis', 'procedure', 'injury', 'death', 'observation']
    description: str = Field(min_length=1, max_length=5000)
    operation: Literal['record', 'correct', 'void'] = 'record'
    target_event_id: UUID | None = None
    occurred_at: datetime | None = None
    diagnosis: str | None = Field(default=None, max_length=5000)
    treatments: list[TreatmentPayload] = Field(default_factory=list, max_length=20)

    @model_validator(mode='after')
    def target(self):
        if (self.operation == 'record') != (self.target_event_id is None):
            raise ValueError('Corrección/anulación requiere evento original; registro nuevo no lo admite')
        return self


class SchedulePayload(Strict):
    kind: Literal['vaccination', 'antibiotic', 'checkup']
    description: str = Field(min_length=1, max_length=3000)
    due_at: datetime
    operation: Literal['plan', 'replace', 'cancel', 'complete'] = 'plan'
    target_schedule_id: UUID | None = None
    completed_event_id: UUID | None = None

    @model_validator(mode='after')
    def target(self):
        if (self.operation == 'plan') != (self.target_schedule_id is None):
            raise ValueError('Operación de agenda requiere plan original')
        if (self.operation == 'complete') != (self.completed_event_id is not None):
            raise ValueError('Completar requiere evento sanitario administrado')
        return self


PAYLOAD_MODELS = {
    'animal_profile': TechnicalPayload,
    'animal_status': StatusPayload,
    'animal_report': ReportPayload,
    'battery_replacement': BatteryPayload,
    'health_record': HealthPayload,
    'health_schedule': SchedulePayload,
}

HEALTH_PRODUCT_POLICIES = {
    'vaccination': {'required': True, 'routes': ('Intramuscular', 'Subcutánea', 'Intranasal')},
    'antibiotic': {'required': True, 'routes': ('Intramuscular', 'Subcutánea', 'Intravenosa', 'Intramamaria', 'Oral')},
    'procedure': {'required': False, 'routes': None},
}


@dataclass(frozen=True)
class Rejection:
    status_code: int
    detail: str


def normalized_payload(action, payload, *, now):
    try:
        obj = PAYLOAD_MODELS[action].model_validate(payload)
    except ValidationError as error:
        return Rejection(422, '; '.join(item['msg'] for item in error.errors()))
    if isinstance(obj, TechnicalPayload) and not obj.model_fields_set:
        return Rejection(422, 'Indica al menos un dato técnico')
    for value in obj.model_dump().values():
        if isinstance(value, datetime) and value.tzinfo is None:
            return Rejection(422, 'Las fechas requieren zona horaria')
    if isinstance(obj, TechnicalPayload) and obj.birth_date and obj.birth_date > now.date():
        return Rejection(422, 'Nacimiento no puede estar en el futuro')
    if isinstance(obj, HealthPayload):
        latest = now + timedelta(minutes=5)
        if obj.occurred_at and obj.occurred_at > latest:
            return Rejection(422, 'Un evento ocurrido no puede estar en el futuro')
        for treatment in obj.treatments:
            at = treatment.administered_at
            if at and (at.tzinfo is None or at > latest):
                return Rejection(422, 'La administración requiere fecha real con zona')
    return obj.model_dump(mode='json', exclude_unset=True)


def action_error(role, action):
    if not change_action_allowed(role, action):
        return Rejection(403, 'Acción no permitida para tu perfil')
    return None


def worker_report_error(role, action, payload):
    if role == 'worker' and action == 'health_record':
        if payload['event_type'] not in WORKER_HEALTH_EVENTS:
            return Rejection(403, 'El trabajador reporta hechos administrados; diagnósticos requieren veterinario')
        if payload.get('diagnosis'):
            return Rejection(403, 'El trabajador no registra diagnósticos')
    return None


def submission_mode(actor, *, remote, trusted):
    if not remote and (can(actor, 'changes.apply_direct') or trusted):
        return 'direct'
    return 'pending'


def approval_error(*, author_active, membership_active):
    if not author_active:
        return Rejection(409, 'El solicitante fue desactivado; rechaza o regulariza la solicitud')
    if not membership_active:
        return Rejection(409, 'La membresía del solicitante ya no está vigente')
    return None


def rejection_reason_error(reason):
    if not reason or not reason.strip():
        return Rejection(422, 'Rechazar requiere motivo')
    return None


def submission_version_error(expected, actual):
    if expected is None:
        return Rejection(422, 'Incluye expected_version de la ficha para evitar sobrescrituras')
    if expected != actual:
        return Rejection(409, 'Versión obsoleta; recarga la ficha')
    return None


def application_version_error(expected, actual):
    if expected is not None and expected != actual:
        return Rejection(409, 'La ficha cambió; reformula o rechaza la solicitud sin sobrescribir datos')
    return None


def holding_error(expected, actual):
    if expected != actual:
        return Rejection(409, 'La permanencia cambió desde la propuesta')
    return None


def historical_target(payload):
    return payload.get('target_event_id') if payload.get('operation') == 'correct' else None


def validate_health_products(payload, historical_routes=()):
    event_type = payload['event_type']
    treatments = payload.get('treatments', [])
    policy = HEALTH_PRODUCT_POLICIES.get(event_type) if payload.get('operation') != 'void' else None
    if policy is None:
        if treatments:
            return Rejection(422, 'Este registro sanitario no admite productos administrados')
        return None
    if policy['required'] and not treatments:
        return Rejection(422, 'Registra al menos un producto aplicado para este tipo de evento')
    if any(not t['product_name'].strip() or not t['route'].strip() or not t['dose_unit'].strip() for t in treatments):
        return Rejection(422, 'Completa el nombre, la unidad de dosis y la vía de cada producto')
    if not policy['routes']:
        return None

    allowed = {route.casefold() for route in policy['routes']}
    unlisted = {(t['product_name'], t['route']) for t in treatments if t['route'].strip().casefold() not in allowed}
    if event_type == 'vaccination' and any(route.strip().casefold() == 'oral' for _, route in unlisted):
        return Rejection(422, 'Selecciona una vía de administración de la lista para la vacunación')
    if historical_target(payload):
        unlisted.difference_update(historical_routes)
    if unlisted:
        return Rejection(422, 'Selecciona una vía de administración de la lista para este tipo de evento')
    return None


@dataclass(frozen=True)
class OriginalEvent:
    event_type: str
    recorded_by: UUID
    operation: str
    superseded: bool


@dataclass(frozen=True)
class SchedulePlan:
    kind: str
    operation: str
    superseded: bool


def worker_correction_error(role, requester_id, original):
    if role in ('worker', 'operator') and (
        original is None or original.event_type not in WORKER_HEALTH_EVENTS or original.recorded_by != requester_id
    ):
        return Rejection(403, 'El trabajador solo puede corregir sus propios reportes sanitarios permitidos')
    return None


@dataclass(frozen=True)
class Application:
    entity_type: str
    values: dict = field(default_factory=dict)
    animal_updates: dict = field(default_factory=dict)
    measurements: dict | None = None
    close_assignments: bool = False
    treatments: tuple[dict, ...] = ()


def _technical_application(payload):
    if 'sex' in payload and payload['sex'] is None:
        return Rejection(422, 'Sexo no puede ser nulo')
    updates = {name: payload[name] for name in ('breed', 'color', 'sex', 'birth_date') if name in payload}
    if updates.get('birth_date'):
        updates['birth_date'] = date.fromisoformat(updates['birth_date'])
    measurements = {name: payload.get(name) for name in ('weight_kg', 'height_cm')}
    return Application('animals', animal_updates=updates,
                       measurements=measurements if any(measurements.values()) else None)


def _status_application(payload):
    status = payload['status']
    closed = status in REMOVED_STATUSES
    updates = {'status': status}
    if closed or status == 'active':
        updates['enabled'] = not closed
    return Application('animals', animal_updates=updates, close_assignments=closed)


def _treatment_values(treatment, occurred_at):
    values = {name: treatment.get(name) for name in (
        'product_name', 'product_registration', 'batch_number', 'dose_value', 'dose_unit', 'route',
        'administered_at', 'withdrawal_meat_until', 'withdrawal_milk_until', 'withdrawal_basis',
    )}
    at = values['administered_at']
    values['administered_at'] = datetime.fromisoformat(at) if at else occurred_at
    for name in ('withdrawal_meat_until', 'withdrawal_milk_until'):
        values[name] = date.fromisoformat(values[name]) if values[name] else None
    return values


def _health_application(payload, now, holding, original, requester_id, requester_role):
    target = payload.get('target_event_id')
    occurred = payload.get('occurred_at')
    at = datetime.fromisoformat(occurred) if occurred else now
    if at < holding['valid_from'] or (holding['valid_to'] is not None and at >= holding['valid_to']):
        return Rejection(422, 'Evento fuera de la permanencia del animal')
    if target:
        if original is None or original.superseded:
            return Rejection(409, 'Evento original ajeno o ya sustituido')
        error = worker_correction_error(requester_role, requester_id, original)
        if error:
            return error
        if original.operation == 'void':
            return Rejection(409, 'No se corrige una anulación; crea un registro documentado nuevo')

    values = {
        'event_type': payload['event_type'], 'operation': payload.get('operation', 'record'),
        'target_event_id': target, 'occurred_at': at, 'description': payload['description'],
        'diagnosis': payload.get('diagnosis'),
    }
    treatments = tuple(_treatment_values(item, at) for item in payload.get('treatments', []))
    return Application('health_events', values, treatments=treatments)


def _schedule_application(payload, schedule, evidence_type):
    target = payload.get('target_schedule_id')
    completed = payload.get('completed_event_id')
    if target and (schedule is None or schedule.operation not in ('plan', 'replace') or schedule.superseded):
        return Rejection(409, 'Selecciona una atención vigente del mismo bovino')
    if completed:
        if schedule is None or payload['kind'] != schedule.kind:
            return Rejection(422, 'Conserva el tipo de la atención al completarla')
        if evidence_type is None:
            return Rejection(422, 'Selecciona un evento sanitario efectivo del mismo bovino')
        if schedule.kind in ('vaccination', 'antibiotic') and evidence_type != schedule.kind:
            return Rejection(422, 'El evento sanitario debe corresponder al tipo de atención planificada')
    return Application('health_schedules', {
        'kind': payload['kind'], 'description': payload['description'], 'due_at': datetime.fromisoformat(payload['due_at']),
        'operation': payload.get('operation', 'plan'), 'target_schedule_id': target, 'completed_event_id': completed,
    })


def plan_application(action, payload, *, now, holding=None, original=None, requester_id=None,
                     requester_role=None, schedule=None, evidence_type=None):
    """Planea la aplicación con hechos del predio ya leídos bajo bloqueo."""
    match action:
        case 'animal_profile':
            return _technical_application(payload)
        case 'animal_status':
            return _status_application(payload)
        case 'animal_report':
            return Application('animal_reports', {'description': payload['description']})
        case 'battery_replacement':
            return Application('maintenance', {'battery_id': payload.get('battery_id'), 'result': payload['result']})
        case 'health_record':
            return _health_application(payload, now, holding, original, requester_id, requester_role)
        case 'health_schedule':
            return _schedule_application(payload, schedule, evidence_type)
    raise ValueError(f'Acción de cambio desconocida: {action}')
