"""Paneles de roles V3 respaldados por persistencia aislada por predio y auditoría."""
import json
import os
import shutil
from datetime import datetime
from pathlib import Path
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import text

# Re-exportaciones explícitas para conservar compatibilidad con scripts, pruebas y módulos V3 existentes.
from .change_requests import (
    HEALTH_PRODUCT_POLICIES as HEALTH_PRODUCT_POLICIES,
    TechnicalPayload as TechnicalPayload,
)
from .db import get_db
from .farm_access import can, ensure, farm_scope, owner, platform_admin
from .farm_period import instant_range as query_period
from .mirror_api import queue_write
from .mirror_policy import mirror_write
from .models import Farm, RuleSettings, User, utcnow
from .report_exports import EXPORT_LIMIT, CsvDelimiter, ExportFormat, export_response
from .security import current_user, hash_password
from .audit_log import audit, global_audit
from .v3_changes import (
    lock_change as lock_change,
    normalized_payload as normalized_payload,
    submit as submit,
)
from .v3_gateways import (
    gateway_record as gateway_record,
    insert_gateway as insert_gateway,
)
from .v3_notices import (
    queue_health_reminders as queue_health_reminders,
)
from .v3_schemas import (
    ChangeIn as ChangeIn,
    FarmIn,
    FarmPatch,
    OwnerConversion,
    OwnerIn,
    OwnerPatch,
    ProfileIn,
    Strict as Strict,
    active_holding as active_holding,
    listing,
    notify as notify,
    owned_account,
    settings_env,
)
from .v3_security import VISIBLE_FARM_ENVIRONMENT, execute, one, rows

router = APIRouter(prefix='/api/v1/v3', tags=['Role workspaces V3'])


@router.get('/profile')
def profile(user=Depends(current_user)):
    return {k: getattr(user, k) for k in ('id', 'username', 'email', 'full_name', 'phone')}


@router.patch('/profile')
def update_profile(body: ProfileIn, user=Depends(current_user), db=Depends(get_db, scope='function')):
    dbuser = db.get(User, user.id)
    dbuser.full_name = body.full_name
    dbuser.phone = body.phone
    dbuser.version += 1
    audit(db, user, 'profile_update', 'user', user.id, after=body.model_dump())
    return {**profile(user), **body.model_dump()}


@router.get('/farms')
def farms(user=Depends(current_user), db=Depends(get_db, scope='function')):
    if user.base_role == 'admin':
        return listing(rows(
            db,
            f'SELECT id,account_id,name,rup,address,active,timezone FROM farms f WHERE {VISIBLE_FARM_ENVIRONMENT} ORDER BY name',
            env=settings_env(),
        ))
    if user.base_role == 'owner':
        return listing(rows(
            db,
            f'SELECT f.id,f.account_id,f.name,f.rup,f.address,f.active,f.timezone FROM farms f JOIN owner_accounts a ON a.id=f.account_id WHERE a.owner_user_id=:u AND a.active AND {VISIBLE_FARM_ENVIRONMENT} ORDER BY f.name',
            u=user.id,
            env=settings_env(),
        ))
    ids = [f['id'] for f in user.farms]
    if not ids:
        return listing([])
    return listing(rows(db, 'SELECT id,account_id,name,rup,address,active,timezone FROM farms WHERE id=ANY(:ids) ORDER BY name', ids=ids))


@router.post('/farms', status_code=201)
def create_farm(body: FarmIn, user=Depends(owner), db=Depends(get_db, scope='function')):
    if user.base_role == 'admin':
        raise HTTPException(422, 'Crea predios desde el contexto de una cuenta dueña')
    account = owned_account(db, user)
    count = one(
        db,
        'SELECT count(*) AS n FROM farms WHERE account_id=:a AND active AND NOT is_demonstration_farm(id,environment)',
        a=account['id'],
    )['n']
    if count >= account['max_farms']:
        raise HTTPException(409, 'Se alcanzó el cupo de predios autorizado')
    farm = Farm(
        id=uuid4(), name=body.name, environment=settings_env(),
        account_id=account['id'], rup=body.rup, address=body.address, active=True,
    )
    db.add(farm)
    db.flush()
    db.add(RuleSettings(farm_id=farm.id))
    execute(db, "INSERT INTO farm_features(farm_id,feature_code) SELECT :f,code FROM features WHERE code<>'fma'", f=farm.id)
    audit(db, user, 'create', 'farm', farm.id, after=body.model_dump())
    return {'id': farm.id, **body.model_dump(), 'active': True}


@router.patch('/farms/{ident}')
def update_farm(ident: UUID, body: FarmPatch, user=Depends(owner), db=Depends(get_db, scope='function')):
    farm = db.get(Farm, ident)
    permitted = (
        farm
        and one(db, f'SELECT id FROM farms f WHERE id=:f AND {VISIBLE_FARM_ENVIRONMENT}', f=ident, env=settings_env())
        and (
            user.base_role == 'admin'
            or one(db, 'SELECT id FROM owner_accounts WHERE id=:a AND owner_user_id=:u AND active', a=farm.account_id, u=user.id)
        )
    )
    if not permitted:
        raise HTTPException(403, 'Predio no autorizado')
    changes = body.model_dump(exclude_unset=True)
    if changes.get('active') is False and one(db, 'SELECT id FROM assignments WHERE farm_id=:f AND valid_to IS NULL LIMIT 1', f=ident):
        raise HTTPException(409, 'Cierra las asignaciones antes de desactivar el predio')
    for k, v in changes.items():
        if k in ('name', 'active') and v is None:
            raise HTTPException(422, 'Nombre y estado no pueden ser nulos')
        setattr(farm, k, v)
    audit(db, user, 'update', 'farm', ident, after=changes)
    return {'id': farm.id, 'name': farm.name, 'rup': farm.rup, 'address': farm.address, 'active': farm.active}


@router.get('/admin/owners')
def owners(user=Depends(platform_admin), db=Depends(get_db, scope='function')):
    return listing(rows(
        db,
        'SELECT a.*,u.email,u.username,u.full_name,u.active AS user_active FROM owner_accounts a JOIN users u ON u.id=a.owner_user_id ORDER BY a.created_at DESC',
    ))


@router.post('/admin/owners', status_code=201)
@mirror_write('admin_order', sealed=('password',))
def create_owner(body: OwnerIn, request: Request, user=Depends(platform_admin), db=Depends(get_db, scope='function')):
    queued = queue_write(request, db, user, body)
    if queued is not None:
        return queued
    email = body.email.strip().lower()
    identity = User(
        id=uuid4(), username=email, email=email, full_name=body.full_name,
        password_hash=hash_password(body.password), role='owner', active=True, farm_id=None,
    )
    db.add(identity)
    db.flush()
    ident = uuid4()
    execute(
        db,
        'INSERT INTO owner_accounts(id,owner_user_id,display_name,max_farms) VALUES(:i,:u,:n,:m)',
        i=ident, u=identity.id, n=body.full_name, m=body.max_farms,
    )
    global_audit(db, user, 'create_owner', 'owner_account', ident, after={'email': email, 'max_farms': body.max_farms})
    return {'id': ident, 'owner_user_id': identity.id, 'email': email, 'full_name': body.full_name, 'max_farms': body.max_farms, 'active': True}


@router.patch('/admin/owners/{ident}')
@mirror_write('admin_order')
def change_owner(ident: UUID, body: OwnerPatch, request: Request, user=Depends(platform_admin), db=Depends(get_db, scope='function')):
    queued = queue_write(request, db, user, body)
    if queued is not None:
        return queued
    account = one(db, 'SELECT * FROM owner_accounts WHERE id=:i FOR UPDATE', i=ident)
    if not account:
        raise HTTPException(404, 'Cuenta no encontrada')
    if body.max_farms is not None:
        count = one(
            db,
            'SELECT count(*) n FROM farms WHERE account_id=:i AND active AND NOT is_demonstration_farm(id,environment)',
            i=ident,
        )['n']
        if body.max_farms < count:
            raise HTTPException(409, 'El cupo no puede ser menor que los predios activos')
        execute(db, 'UPDATE owner_accounts SET max_farms=:m WHERE id=:i', m=body.max_farms, i=ident)
    if body.active is not None:
        execute(db, 'UPDATE owner_accounts SET active=:v WHERE id=:i', v=body.active, i=ident)
        execute(db, 'UPDATE users SET active=:v WHERE id=:u', v=body.active, u=account['owner_user_id'])
        if not body.active:
            execute(db, 'UPDATE login_sessions SET revoked_at=now() WHERE user_id=:u', u=account['owner_user_id'])
    if body.full_name:
        execute(db, 'UPDATE users SET full_name=:n WHERE id=:u', n=body.full_name, u=account['owner_user_id'])
        execute(db, 'UPDATE owner_accounts SET display_name=:n WHERE id=:i', n=body.full_name, i=ident)
    global_audit(db, user, 'update_owner', 'owner_account', ident, after=body.model_dump(exclude_unset=True))
    return one(db, 'SELECT * FROM owner_accounts WHERE id=:i', i=ident)


@router.get('/admin/users')
def admin_users(user=Depends(platform_admin), db=Depends(get_db, scope='function')):
    return listing(rows(db, 'SELECT id,username,email,full_name,phone,role,active FROM users ORDER BY username LIMIT 500'))


@router.patch('/admin/users/{ident}')
@mirror_write('admin_order')
def change_user(ident: UUID, body: OwnerPatch, request: Request, user=Depends(platform_admin), db=Depends(get_db, scope='function')):
    queued = queue_write(request, db, user, body)
    if queued is not None:
        return queued
    target = db.get(User, ident)
    if not target:
        raise HTTPException(404, 'Usuario no encontrado')
    if target.role == 'admin' or target.id == user.id:
        raise HTTPException(403, 'Este formulario no modifica administradores')
    if body.full_name:
        target.full_name = body.full_name
    if body.active is not None:
        target.active = body.active
        if not body.active:
            execute(db, 'UPDATE login_sessions SET revoked_at=now() WHERE user_id=:u', u=ident)
    global_audit(db, user, 'update_user', 'user', ident, after=body.model_dump(exclude_unset=True))
    return {'id': ident, 'active': target.active, 'full_name': target.full_name}


@router.post('/admin/users/{ident}/owner')
@mirror_write('admin_order')
def convert_to_owner(ident: UUID, body: OwnerConversion, request: Request, user=Depends(platform_admin), db=Depends(get_db, scope='function')):
    # Conserva identidad, membresías por predio e historial autoral previos al ascenso a dueño.
    queued = queue_write(request, db, user, body)
    if queued is not None:
        return queued
    target = one(db, 'SELECT id,role,active,full_name,username FROM users WHERE id=:i FOR UPDATE', i=ident)
    if not target:
        raise HTTPException(404, 'Usuario no encontrado')
    if target['role'] in ('admin', 'owner'):
        raise HTTPException(409, 'La cuenta ya es dueño o administrador')
    if not target['active']:
        raise HTTPException(409, 'Reactiva la cuenta antes de convertirla en dueño')
    account = one(db, 'SELECT id FROM owner_accounts WHERE owner_user_id=:u FOR UPDATE', u=ident)
    account_id = account['id'] if account else uuid4()
    if account:
        execute(db, 'UPDATE owner_accounts SET active=true,max_farms=:m WHERE id=:i', m=body.max_farms, i=account_id)
    else:
        execute(
            db,
            'INSERT INTO owner_accounts(id,owner_user_id,display_name,max_farms) VALUES(:i,:u,:n,:m)',
            i=account_id, u=ident, n=target['full_name'] or target['username'], m=body.max_farms,
        )
    # farm_id NULL: un predio previo heredado nunca debe quedar enlazado a la nueva cuenta dueña.
    execute(db, "UPDATE users SET role='owner',farm_id=NULL WHERE id=:u", u=ident)
    execute(db, 'UPDATE login_sessions SET revoked_at=now() WHERE user_id=:u AND revoked_at IS NULL', u=ident)
    global_audit(
        db, user, 'convert_to_owner', 'user', ident,
        before={'role': target['role']},
        after={'role': 'owner', 'owner_account_id': str(account_id), 'max_farms': body.max_farms},
    )
    return {'id': ident, 'role': 'owner', 'owner_account_id': account_id, 'max_farms': body.max_farms}


@router.get('/admin/kpis')
def kpis(
    account_id: UUID | None = None,
    farm_id: UUID | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    user=Depends(platform_admin),
    db=Depends(get_db, scope='function'),
):
    now = utcnow()
    alert_start, alert_end = query_period(start, end, 30, now)
    usage_start, usage_end = query_period(start, end, 1, now)
    filt = (' AND f.account_id=:a' if account_id else '') + (' AND f.id=:f' if farm_id else ' AND NOT is_demonstration_farm(f.id,f.environment)')
    p = {**({'a': account_id} if account_id else {}), **({'f': farm_id} if farm_id else {})}
    if farm_id and not one(db, 'SELECT id FROM farms WHERE id=:f' + (' AND account_id=:a' if account_id else ''), **p):
        raise HTTPException(422, 'El predio no pertenece a la cuenta seleccionada')

    def count(query):
        return db.execute(text(query), p).scalar_one()

    alerts = rows(
        db,
        'SELECT (e.opened_at AT TIME ZONE f.timezone)::date AS day,count(*) AS count FROM events e JOIN farms f ON f.id=e.farm_id WHERE e.opened_at>=:start AND e.opened_at<:end'
        + filt
        + ' GROUP BY 1 ORDER BY 1',
        start=alert_start,
        end=alert_end,
        **p,
    )
    if account_id or farm_id:
        users_count = count(
            "SELECT count(DISTINCT u.id) FROM users u WHERE u.active AND (EXISTS(SELECT 1 FROM owner_accounts a JOIN farms f ON f.account_id=a.id WHERE a.owner_user_id=u.id"
            + filt
            + ") OR EXISTS(SELECT 1 FROM farm_memberships m JOIN farms f ON f.id=m.farm_id WHERE m.user_id=u.id AND m.valid_from<=now() AND (m.valid_to IS NULL OR m.valid_to>now())"
            + filt
            + "))"
        )
    else:
        users_count = count('SELECT count(*) FROM users WHERE active')
    usage = one(
        db,
        "SELECT count(*) AS requests,count(*) FILTER(WHERE m.status_code>=400) AS error_requests,coalesce(sum(m.request_bytes),0) AS request_bytes,coalesce(sum(m.response_bytes),0) AS response_bytes,percentile_cont(0.95) WITHIN GROUP(ORDER BY m.duration_ms) AS p95_ms FROM request_metrics m LEFT JOIN farms f ON f.id=m.farm_id WHERE m.occurred_at>=:start AND m.occurred_at<:end"
        + filt,
        start=usage_start,
        end=usage_end,
        **p,
    )
    disk = shutil.disk_usage('/app' if os.path.exists('/app') else '/')
    try:
        load_1m = os.getloadavg()[0]
    except (AttributeError, OSError, NotImplementedError):
        load_1m = None
    resources = {'database_bytes': db.scalar(text('SELECT pg_database_size(current_database())')), 'disk_free_bytes': disk.free, 'load_1m': load_1m}
    try:
        resources['api_rss_bytes'] = int(Path('/proc/self/statm').read_text().split()[1]) * os.sysconf('SC_PAGE_SIZE')
    except (OSError, ValueError, IndexError, AttributeError, NotImplementedError):
        resources['api_rss_bytes'] = None
    return {
        'generated_at': now, 'period': {'start': alert_start, 'end': alert_end},
        'usage_period': {'start': usage_start, 'end': usage_end}, 'usage_24h': usage,
        'instance_resources': resources, 'users': users_count,
        'animals': count('SELECT count(*) FROM animals a JOIN farms f ON f.id=a.farm_id WHERE a.enabled AND EXISTS(SELECT 1 FROM animal_holdings h WHERE h.animal_id=a.id AND h.farm_id=f.id AND h.valid_from<=now() AND (h.valid_to IS NULL OR h.valid_to>now()))' + filt),
        'farms': count('SELECT count(*) FROM farms f WHERE f.active' + filt),
        'sectors': count('SELECT count(*) FROM sectors s JOIN farms f ON f.id=s.farm_id WHERE s.active' + filt),
        'installed_devices': count('SELECT count(DISTINCT x.device_id) FROM assignments x JOIN farms f ON f.id=x.farm_id WHERE x.valid_from<=now() AND (x.valid_to IS NULL OR x.valid_to>now())' + filt),
        'inventoried_devices': count('SELECT count(*) FROM devices d JOIN farms f ON f.id=d.farm_id WHERE true' + filt),
        'software_modules': count('SELECT count(DISTINCT x.feature_code) FROM farm_features x JOIN farms f ON f.id=x.farm_id WHERE x.enabled' + filt),
        'alerts_by_day': alerts, 'requests': usage['requests'], 'error_requests': usage['error_requests'],
        'farm_options': rows(db, f'SELECT id,name,account_id FROM farms f WHERE {VISIBLE_FARM_ENVIRONMENT} ORDER BY name,id', env=settings_env()),
        'accounts': rows(db, 'SELECT id,display_name FROM owner_accounts ORDER BY display_name,id'),
    }


AUDIT_EXPORT_COLUMNS = ('Fecha', 'Actor', 'Usuario', 'Entidad', 'Identificador', 'Acción', 'Predio', 'Estado anterior', 'Estado posterior')


def audit_filters(user, q, actor_id, action, entity, farm_id, start, end):
    ensure(user, 'audit.read')
    predicates = []
    p = {}
    if not can(user, 'audit.platform'):
        if farm_id and farm_id != farm_scope(user):
            raise HTTPException(403, 'Predio no autorizado')
        farm_id = farm_scope(user)
        predicates.extend(["a.object_type<>'account_request'", "a.action<>'account_closure_requested'"])
    if farm_id:
        predicates.append('a.farm_id=:f')
        p['f'] = farm_id
    for name, value, column in [('actor', actor_id, 'a.actor_id'), ('action', action, 'a.action'), ('entity', entity, 'a.object_type')]:
        if value:
            predicates.append(column + '=:' + name)
            p[name] = value
    if start or end:
        period_start, period_end = query_period(start, end, 30, utcnow())
        predicates.extend(['a.at>=:start', 'a.at<:end'])
        p.update(start=period_start, end=period_end)
    if q and q.strip():
        predicates.append("concat_ws(' ',a.action,a.object_type,a.actor_id::text,u.username,u.full_name) ILIKE :q")
        p['q'] = '%' + q.strip().replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
    where = ' WHERE ' + ' AND '.join(predicates) if predicates else ''
    return ' FROM audit_log a LEFT JOIN users u ON u.id=a.actor_id' + where, p, farm_id


@router.get('/audit')
def audits(
    user=Depends(current_user), db=Depends(get_db, scope='function'),
    limit: int = Query(100, ge=1, le=100), offset: int = Query(0, ge=0),
    q: str | None = Query(None, max_length=200), actor_id: UUID | None = None,
    action: str | None = Query(None, max_length=100), entity: str | None = Query(None, max_length=100),
    farm_id: UUID | None = None, start: datetime | None = None, end: datetime | None = None,
):
    source, p, farm_id = audit_filters(user, q, actor_id, action, entity, farm_id, start, end)
    data = rows(
        db,
        'SELECT a.id,a.farm_id,a.actor_id,a.object_type,a.object_id,a.action,a.at,u.username AS actor_name,u.username AS username,a.before,a.after'
        + source + ' ORDER BY a.at DESC,a.id LIMIT :n OFFSET :offset',
        n=limit, offset=offset, **p,
    )
    total = one(db, 'SELECT count(*) AS n' + source, **p)['n']
    audit(db, user, 'read_audit', 'audit_log', after={'scope': 'farm' if farm_id else 'platform'})
    return {'items': data, 'total': total}


@router.get('/audit/export')
def export_audits(
    format: ExportFormat = 'xlsx', delimiter: CsvDelimiter = 'comma',
    user=Depends(current_user), db=Depends(get_db, scope='function'),
    q: str | None = Query(None, max_length=200), actor_id: UUID | None = None,
    action: str | None = Query(None, max_length=100), entity: str | None = Query(None, max_length=100),
    farm_id: UUID | None = None, start: datetime | None = None, end: datetime | None = None,
):
    """Download the same audit selection shown on screen, newest first."""
    source, p, farm_id = audit_filters(user, q, actor_id, action, entity, farm_id, start, end)
    total = one(db, 'SELECT count(*) AS n' + source, **p)['n']
    if total > EXPORT_LIMIT:
        raise HTTPException(422, 'La auditoría supera las 50.000 filas. Acota el período o los filtros.')
    farm = one(db, 'SELECT name,timezone FROM farms WHERE id=:f', f=farm_id) if farm_id else None
    zone = ZoneInfo(farm['timezone'] if farm else 'America/Santiago')
    statement = text(
        """SELECT a.at,coalesce(u.full_name,u.username,'Servicio del sistema') AS actor,u.username,a.object_type,a.object_id,a.action,
        f.name AS farm_name,a.before,a.after"""
        + source.replace(' FROM audit_log a', ' FROM audit_log a LEFT JOIN farms f ON f.id=a.farm_id', 1)
        + ' ORDER BY a.at DESC,a.id'
    ).execution_options(yield_per=1000)

    def state(value):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str) if value is not None else None

    filters = [('Búsqueda', q), ('Actor', actor_id), ('Acción', action), ('Entidad', entity), ('Desde', p.get('start')), ('Hasta', p.get('end'))]
    metadata = [
        ('Alcance', farm['name'] if farm else 'Plataforma completa'), ('Zona horaria', zone.key),
        ('Generado', utcnow()), ('Registros', total),
        *[(label, value) for label, value in filters if value],
    ]
    audit(db, user, 'export_audit', 'audit_log', after={'scope': 'farm' if farm_id else 'platform', 'format': format, 'rows': total})
    with db.execute(statement, p) as results:
        return export_response(
            AUDIT_EXPORT_COLUMNS,
            ([r.at, r.actor, r.username, r.object_type, r.object_id, r.action, r.farm_name, state(r.before), state(r.after)] for r in results),
            format=format, filename='geocattle-auditoria', title='Auditoría', zone=zone, metadata=metadata, delimiter=delimiter,
        )
