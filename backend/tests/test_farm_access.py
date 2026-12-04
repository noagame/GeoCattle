"""Tabla de permisos por rol y predio, sin PostgreSQL."""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from geocattle import farm_access
from geocattle.farm_access import (CAPABILITIES, can, capabilities_for, change_action_allowed, ensure,
                                   farm_scope, record)


def actor(role, base_role=None, farm_id='farm'):
    return SimpleNamespace(role=role, base_role=base_role or role, farm_id=farm_id)


@pytest.mark.parametrize('role,expected', [
    ('owner', {'farm.manage', 'farm.write', 'team.manage', 'team.invite', 'audit.read', 'changes.propose',
               'changes.review', 'changes.apply_direct', 'changes.track', 'drafts.use', 'reports.herd', 'reports.farm'}),
    ('admin', {'farm.manage', 'farm.write', 'team.manage', 'audit.read', 'audit.platform', 'changes.propose',
               'changes.review', 'changes.apply_direct', 'changes.track', 'drafts.use', 'reports.herd', 'reports.farm',
               'platform.admin'}),
    ('worker', {'farm.write', 'changes.propose', 'changes.track', 'reports.herd'}),
    ('veterinarian', {'farm.write', 'changes.propose', 'changes.apply_direct', 'drafts.use', 'reports.herd'}),
    ('viewer', set()),
])
def test_role_capabilities(role, expected):
    assert set(capabilities_for(actor(role))) == expected


def test_only_owner_invites_and_admin_audits_platform():
    assert can(actor('owner'), 'team.invite') and not can(actor('admin'), 'team.invite')
    assert can(actor('admin'), 'audit.platform') and not can(actor('owner'), 'audit.platform')


def test_change_actions_by_role():
    assert change_action_allowed('worker', 'battery_replacement')
    assert not change_action_allowed('worker', 'animal_profile')
    assert change_action_allowed('veterinarian', 'health_schedule')
    assert not change_action_allowed('veterinarian', 'animal_status')
    assert change_action_allowed('owner', 'animal_status')


def test_denial_uses_table_message_or_override():
    with pytest.raises(HTTPException) as denied:
        ensure(actor('worker'), 'farm.manage')
    assert (denied.value.status_code, denied.value.detail) == (403, CAPABILITIES['farm.manage'].denied)
    with pytest.raises(HTTPException) as custom:
        ensure(actor('viewer'), 'reports.herd', 'Otro motivo')
    assert custom.value.detail == 'Otro motivo'


def test_missing_farm_is_one_conflict():
    with pytest.raises(HTTPException) as missing:
        farm_scope(actor('owner', farm_id=None))
    assert missing.value.status_code == 409
    with pytest.raises(ValueError):
        record(None, 'users', 'x', actor('owner'))


def test_step_up_capability_is_enforced_by_the_dependency(monkeypatch):
    calls = []
    monkeypatch.setattr(farm_access, 'require_step_up', calls.append)
    request = object()
    assert farm_access.team_manager(request, actor('owner')).role == 'owner'
    assert calls == [request]
    farm_access.owner(request, actor('owner'))
    assert calls == [request]

