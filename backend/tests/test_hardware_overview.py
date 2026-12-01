import os
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from geocattle.models import Animal, Assignment, Device, Event, Telemetry, utcnow
from test_v3_api import v3


pytestmark = pytest.mark.skipif(not os.environ.get('TEST_DATABASE_URL'), reason='Requiere PostgreSQL/PostGIS de QA')
OVERVIEW = '/api/v1/hardware/overview'


@pytest.fixture
def now(monkeypatch):
    instant = utcnow()
    monkeypatch.setattr('geocattle.hardware_api.datetime', SimpleNamespace(now=lambda tz: instant.astimezone(tz)))
    return instant


def add_device(db, farm, received_at=None):
    device = Device(farm_id=farm.id, hardware_id=f'QA-{uuid4()}', name='Collar QA',
                    transport='academic', interval_seconds=30, last_received_at=received_at)
    db.add(device)
    db.flush()
    return device


def add_reading(db, device, observed_at, assignment=None):
    db.add(Telemetry(farm_id=device.farm_id, device_id=device.id,
                     assignment_id=assignment.id if assignment else None,
                     animal_id=assignment.animal_id if assignment else None,
                     session_id='qa', seq=1, observed_at=observed_at, received_at=observed_at,
                     gnss_valid=False, source='academic'))


def add_assignment(db, device, animal, valid_from, valid_to=None):
    assignment = Assignment(farm_id=device.farm_id, device_id=device.id, animal_id=animal.id,
                            valid_from=valid_from, valid_to=valid_to)
    db.add(assignment)
    db.flush()
    return assignment


def add_event(db, device, event_type, now, *, animal=None, resolved=False):
    db.add(Event(farm_id=device.farm_id, device_id=device.id, animal_id=animal.id if animal else None,
                 type=event_type, severity='warning', attention='acknowledged',
                 condition='resolved' if resolved else 'active', opened_at=now,
                 resolved_at=now if resolved else None))


def overview_items(client):
    response = client.get(OVERVIEW)
    assert response.status_code == 200, response.text
    return {item['hardware_id']: item for item in response.json()['items']}


def test_overview_groups_from_current_assignment_and_active_alerts(v3, now):
    db, farm, animal = v3.db, v3.farms['owner'], v3.animals['owner']
    collar = add_device(db, farm, now)
    other_collar = add_device(db, farm)
    previous_animal = Animal(farm_id=farm.id, diio=f'QA-{uuid4()}', name='Bovino anterior', orientation='milk')
    db.add(previous_animal)
    db.flush()
    previous_assignment = add_assignment(db, collar, previous_animal, now - timedelta(days=1), now)
    add_reading(db, collar, now - timedelta(seconds=10), previous_assignment)
    add_assignment(db, collar, animal, now)
    add_event(db, collar, 'low_activity', now, resolved=True)
    add_event(db, other_collar, 'proximity', now, animal=previous_animal)
    db.commit()

    client = v3.client('owner')
    green = overview_items(client)[collar.hardware_id]
    assert green['group'] == 'green'
    assert green['active_alerts'] == 0
    assert green['assigned_animal'] == {'id': str(animal.id), 'name': animal.name, 'diio': animal.diio}
    assert green['latest']['animal_name'] == previous_animal.name

    add_event(db, collar, 'low_battery', now)
    add_event(db, other_collar, 'escape', now, animal=animal)
    add_event(db, collar, 'high_surface_temperature', now, animal=animal)
    db.commit()
    yellow = overview_items(client)[collar.hardware_id]
    assert yellow['group'] == 'yellow'
    assert yellow['active_alerts'] == 3

    collar.last_received_at = now - timedelta(seconds=121)
    db.commit()
    stale = overview_items(client)[collar.hardware_id]
    assert stale['communication_status'] == 'stale'
    assert stale['group'] == 'red'
    assert stale['active_alerts'] == 3


@pytest.mark.parametrize('assignment_status', ['unassigned', 'expired', 'future'])
def test_overview_red_without_current_assignment(v3, now, assignment_status):
    db, farm, animal = v3.db, v3.farms['owner'], v3.animals['owner']
    collar = add_device(db, farm, now)
    reading_at = now - timedelta(seconds=10)
    previous_assignment = None
    if assignment_status == 'expired':
        previous_assignment = add_assignment(db, collar, animal, now - timedelta(days=1), now)
    elif assignment_status == 'future':
        add_assignment(db, collar, animal, now + timedelta(seconds=1))
    add_reading(db, collar, reading_at, previous_assignment)
    add_event(db, collar, 'low_battery', now)
    db.commit()

    item = overview_items(v3.client('owner'))[collar.hardware_id]
    assert item['communication_status'] == 'recent'
    assert item['assigned_animal'] is None
    assert item['active_alerts'] == 1
    assert item['group'] == 'red'
    if previous_assignment:
        assert item['latest']['animal_name'] == animal.name


def test_overview_red_without_readings_or_with_active_communication_timeout(v3, now):
    db, farm, animal = v3.db, v3.farms['owner'], v3.animals['owner']
    collar = add_device(db, farm, now)
    assignment = add_assignment(db, collar, animal, now - timedelta(minutes=1))
    db.commit()

    client = v3.client('owner')
    empty = overview_items(client)[collar.hardware_id]
    assert empty['communication_status'] == 'recent'
    assert empty['latest'] is None
    assert empty['group'] == 'red'

    add_reading(db, collar, now, assignment)
    add_event(db, collar, 'communication_timeout', now, animal=animal)
    db.commit()
    disconnected = overview_items(client)[collar.hardware_id]
    assert disconnected['communication_status'] == 'recent'
    assert disconnected['latest'] is not None
    assert disconnected['active_alerts'] == 1
    assert disconnected['group'] == 'red'


def test_overview_scopes_collars_assignments_and_alerts_to_active_farm(v3, now):
    db = v3.db
    collars, animals = {}, {}
    for owner in ('owner', 'other_owner'):
        collar = collars[owner] = add_device(db, v3.farms[owner], now)
        animal = animals[owner] = v3.animals[owner]
        assignment = add_assignment(db, collar, animal, now)
        add_reading(db, collar, now, assignment)
    add_event(db, collars['other_owner'], 'low_battery', now, animal=animals['other_owner'])
    db.commit()

    for owner, group, alert_count in [('owner', 'green', 0), ('other_owner', 'yellow', 1)]:
        items = overview_items(v3.client(owner))
        hardware_id = collars[owner].hardware_id
        assert set(items) == {hardware_id}
        item = items[hardware_id]
        assert item['assigned_animal']['id'] == str(animals[owner].id)
        assert item['active_alerts'] == alert_count
        assert item['group'] == group
    assert v3.client('viewer').get(OVERVIEW).status_code == 200
    assert v3.client('owner', login=False).get(OVERVIEW).status_code == 401
