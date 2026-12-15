from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from geocattle import change_requests as rules

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
HOLDING = {'valid_from': NOW - timedelta(days=1), 'valid_to': None}
ACTOR = uuid4()


def error(result, code, message):
    assert isinstance(result, rules.Rejection)
    assert (result.status_code, result.detail) == (code, message)


@pytest.mark.parametrize('role,action,allowed', [
    ('worker', 'animal_report', True), ('worker', 'animal_profile', False),
    ('veterinarian', 'health_schedule', True), ('veterinarian', 'animal_status', False),
    ('owner', 'animal_status', True), ('owner', 'health_record', True),
])
def test_actions(role, action, allowed):
    assert (rules.action_error(role, action) is None) == allowed


@pytest.mark.parametrize('role,author,allowed', [
    ('worker', ACTOR, True), ('worker', uuid4(), False),
    ('veterinarian', uuid4(), True), ('owner', uuid4(), True),
])
def test_correction_author(role, author, allowed):
    original = rules.OriginalEvent('observation', author, 'record', False)
    assert (rules.worker_correction_error(role, ACTOR, original) is None) == allowed


def health(**updates):
    return {'event_type': 'observation', 'description': 'Observación', **updates}


def test_health_validity_and_history():
    def plan(payload, original=None):
        return rules.plan_application('health_record', payload, now=NOW, holding=HOLDING, original=original, requester_id=ACTOR, requester_role='worker')
    assert isinstance(plan(health()), rules.Application)
    error(plan(health(occurred_at=(NOW - timedelta(days=2)).isoformat())), 422, 'Evento fuera de la permanencia del animal')
    error(plan(health(target_event_id=str(uuid4())), rules.OriginalEvent('observation', ACTOR, 'void', False)), 409, 'No se corrige una anulación; crea un registro documentado nuevo')
    error(plan(health(target_event_id=str(uuid4())), rules.OriginalEvent('observation', ACTOR, 'record', True)), 409, 'Evento original ajeno o ya sustituido')


@pytest.mark.parametrize('operation', ['plan', 'replace', 'cancel'])
def test_schedule_operations(operation):
    payload = {'kind': 'vaccination', 'description': 'Atención', 'due_at': NOW.isoformat(), 'operation': operation}
    if operation != 'plan':
        payload['target_schedule_id'] = str(uuid4())
    result = rules.plan_application('health_schedule', payload, now=NOW, schedule=rules.SchedulePlan('vaccination', 'plan', False))
    assert isinstance(result, rules.Application)
    assert result.values['operation'] == operation


def test_schedule_completion_evidence():
    payload = {'kind': 'vaccination', 'description': 'Atención', 'due_at': NOW.isoformat(), 'operation': 'complete', 'target_schedule_id': str(uuid4()), 'completed_event_id': str(uuid4())}
    def plan(schedule, evidence):
        return rules.plan_application('health_schedule', payload, now=NOW, schedule=schedule, evidence_type=evidence)
    error(plan(rules.SchedulePlan('antibiotic', 'plan', False), 'vaccination'), 422, 'Conserva el tipo de la atención al completarla')
    schedule = rules.SchedulePlan('vaccination', 'plan', False)
    error(plan(schedule, None), 422, 'Selecciona un evento sanitario efectivo del mismo bovino')
    error(plan(schedule, 'antibiotic'), 422, 'El evento sanitario debe corresponder al tipo de atención planificada')
    assert isinstance(plan(schedule, 'vaccination'), rules.Application)
    error(plan(rules.SchedulePlan('vaccination', 'plan', True), 'vaccination'), 409, 'Selecciona una atención vigente del mismo bovino')


def test_product_policies_and_historical_route():
    treatment = {'product_name': 'Producto', 'route': 'Oral', 'dose_unit': 'ml'}
    payload = health(event_type='vaccination', treatments=[treatment])
    error(rules.validate_health_products(payload), 422, 'Selecciona una vía de administración de la lista para la vacunación')
    payload['operation'] = 'correct'
    payload['target_event_id'] = str(uuid4())
    error(rules.validate_health_products(payload, [('Producto', 'Oral')]), 422, 'Selecciona una vía de administración de la lista para la vacunación')
    treatment['route'] = 'Histórica'
    assert rules.validate_health_products(payload, [('Producto', 'Histórica')]) is None
    error(rules.validate_health_products(payload), 422, 'Selecciona una vía de administración de la lista para este tipo de evento')
    error(rules.validate_health_products(health(event_type='antibiotic')), 422, 'Registra al menos un producto aplicado para este tipo de evento')
    error(rules.validate_health_products(health(operation='void', treatments=[treatment])), 422, 'Este registro sanitario no admite productos administrados')
