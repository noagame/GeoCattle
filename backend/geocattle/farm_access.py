"""Acceso al predio: quién puede hacer qué en el predio activo.

Este módulo es la única fuente de la autorización por rol y predio. Los endpoints
declaran el permiso que necesitan y reciben al actor ya validado:

- ``require(nombre)``: dependencia FastAPI. Aplica sesión, CSRF y MFA mediante
  ``current_user``, el permiso de la tabla y la doble verificación reciente si la
  tabla la exige.
- ``can(actor, nombre)`` y ``ensure(actor, nombre)``: la misma regla dentro de un
  handler, cuando el permiso depende de datos de la petición.
- ``farm_scope(actor)`` y ``active_farm(db, actor)``: el predio activo, con un solo
  error cuando falta.
- ``record`` (SQL) y ``entity`` (ORM): cargan un recurso del predio activo y
  responden 403 si pertenece a otro predio o no existe.
- ``capabilities_for(actor)``: la tabla resuelta que la web usa para su navegación.

La tabla ``CAPABILITIES`` es pura y se prueba sin PostgreSQL.
"""
from dataclasses import dataclass

from fastapi import Depends, HTTPException, Request
from sqlalchemy import select

from .mirror_policy import WRITE_DENIED
from .models import Farm
from .security import current_user
from .settings import settings
from .v3_security import one, require_step_up

NO_FARM = 'Selecciona un predio autorizado para continuar'
OUTSIDE_FARM = 'Recurso no autorizado para este predio'
PLATFORM_ADMIN_REQUIRED = 'Se requiere administrador de plataforma'


@dataclass(frozen=True)
class Capability:
    roles: frozenset
    denied: str
    step_up: bool = False


def _capability(roles, denied, step_up=False):
    return Capability(frozenset(roles), denied, step_up)


OWNER_ROLES = ('owner', 'admin')
COLLABORATOR_ROLES = ('owner', 'admin', 'worker', 'veterinarian')

# Rol activo en el predio -> permisos. Agrega aquí cada permiso nuevo.
CAPABILITIES = {
    'farm.manage': _capability(OWNER_ROLES, 'Se requiere perfil propietario'),
    'farm.write': _capability((*COLLABORATOR_ROLES, 'operator'), 'Sin permiso de escritura'),
    'team.manage': _capability(OWNER_ROLES, 'Se requiere perfil propietario', step_up=True),
    'team.invite': _capability(('owner',), 'Solo el dueño del predio puede invitar colaboradores; soporte administra los ya incorporados'),
    'audit.read': _capability(OWNER_ROLES, 'Sin permiso de auditoría'),
    'audit.platform': _capability(('admin',), 'Sin permiso de auditoría'),
    'changes.propose': _capability(COLLABORATOR_ROLES, 'Sin permiso para proponer cambios'),
    'changes.review': _capability(OWNER_ROLES, 'Se requiere perfil propietario'),
    'changes.apply_direct': _capability(('owner', 'admin', 'veterinarian'), 'Sin permiso para aplicar cambios'),
    'changes.track': _capability(('owner', 'admin', 'worker'), 'Sin permiso para seguir solicitudes'),
    'drafts.use': _capability(('owner', 'admin', 'veterinarian'), 'Sin permiso para gestionar borradores'),
    'reports.herd': _capability(COLLABORATOR_ROLES, 'Sin permiso para reportes del rebaño'),
    'reports.farm': _capability(OWNER_ROLES, 'Los indicadores del predio son del dueño o administrador'),
}

# Acciones de cambio por rol. Un rol ausente puede proponer todas las acciones.
CHANGE_ACTIONS = {
    'worker': frozenset({'animal_status', 'animal_report', 'health_record', 'battery_replacement'}),
    'veterinarian': frozenset({'animal_profile', 'health_record', 'health_schedule'}),
}
# El trabajador reporta hechos administrados; los diagnósticos requieren veterinario.
WORKER_HEALTH_EVENTS = frozenset({'vaccination', 'antibiotic', 'observation'})


def can(actor, name):
    return getattr(actor, 'role', None) in CAPABILITIES[name].roles


def ensure(actor, name, detail=None):
    if not can(actor, name):
        raise HTTPException(403, detail or CAPABILITIES[name].denied)
    return actor


def is_platform_admin(actor):
    return getattr(actor, 'base_role', None) == 'admin'


def capabilities_for(actor):
    names = [name for name in CAPABILITIES if can(actor, name)]
    if is_platform_admin(actor):
        names.append('platform.admin')
    return sorted(names)


def change_action_allowed(role, action):
    allowed = CHANGE_ACTIONS.get(role)
    return allowed is None or action in allowed


def require(name):
    """Dependencia que entrega el actor con el permiso ``name`` ya comprobado."""
    capability = CAPABILITIES[name]

    def dependency(request: Request, user=Depends(current_user)):
        ensure(user, name)
        if capability.step_up:
            require_step_up(request)
        return user

    dependency.__name__ = 'require_' + name.replace('.', '_')
    return dependency


def platform_admin(request: Request, user=Depends(current_user)):
    if not is_platform_admin(user):
        replica_write = settings().mirror_mode == 'replica' and request.method != 'GET'
        raise HTTPException(403, WRITE_DENIED if replica_write else PLATFORM_ADMIN_REQUIRED)
    return user


owner = require('farm.manage')
operator = require('farm.write')
team_manager = require('team.manage')


def farm_scope(actor):
    if not actor.farm_id:
        raise HTTPException(409, NO_FARM)
    return actor.farm_id


def active_farm(db, actor):
    farm = db.get(Farm, farm_scope(actor))
    if not farm:
        raise HTTPException(403, 'Predio no autorizado')
    return farm


_FARM_TABLES = frozenset({'farms', 'farm_memberships', 'trust_grants', 'change_requests', 'gateways',
                          'animals', 'devices', 'health_events', 'health_schedules'})


def record(db, table, ident, actor, lock=False):
    """Fila SQL de ``table`` dentro del predio activo."""
    if table not in _FARM_TABLES:
        raise ValueError(f'Tabla sin alcance de predio: {table}')
    key = 'id' if table == 'farms' else 'farm_id'
    result = one(db, f'SELECT * FROM {table} WHERE id=:i AND {key}=:f' + (' FOR UPDATE' if lock else ''),
                 i=ident, f=farm_scope(actor))
    if not result:
        raise HTTPException(403, OUTSIDE_FARM)
    return result


def entity(db, model, ident, actor, lock=False, *, no_key_update=False):
    """Entidad ORM ``model`` dentro del predio activo."""
    # Sin predio activo no hay recurso visible: responde 403, igual que una clave ajena.
    query = select(model).where(model.id == ident, model.farm_id == actor.farm_id)
    row = db.scalar(query.with_for_update(key_share=no_key_update) if lock else query)
    if not row:
        raise HTTPException(403, OUTSIDE_FARM)
    return row
