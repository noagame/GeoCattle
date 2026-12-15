"""Gestión de equipo V3: invitaciones, enrolamiento, membresías y confianza."""
import secrets
from types import SimpleNamespace
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select

from . import farm_access as access
from .audit_log import audit
from .db import get_db
from .farm_access import ensure, farm_scope, owner, team_manager
from .invitation_mail import invitation_public_url, invitation_url, queue_acceptance, queue_invitation
from .mirror_api import queue_write
from .mirror_policy import mirror_write
from .models import User, utcnow
from .security import AttemptLimiter, hash_password, invitation_hash, public_origin, token_hash, verify_password
from .settings import settings
from .v3_operation_auth import require_operation
from .v3_schemas import EnrolIn, EnrolTokenIn, InviteIn, MembershipPatch, TrustIn, listing, notify, settings_env
from .v3_security import VISIBLE_FARM_ENVIRONMENT, execute, farms_for, one, rows

router = APIRouter(prefix='/api/v1/v3', tags=['Role workspaces V3'])

_enrol_preview_ip_limiter = AttemptLimiter(max_attempts=20, window_seconds=300, max_buckets=10_000)
_enrol_preview_token_limiter = AttemptLimiter(max_attempts=10, window_seconds=300, max_buckets=10_000)
_enrol_ip_limiter = AttemptLimiter(max_attempts=30, window_seconds=300, max_buckets=10_000)
_enrol_token_limiter = AttemptLimiter(max_attempts=10, window_seconds=300, max_buckets=10_000)
_enrol_account_limiter = AttemptLimiter(max_attempts=10, window_seconds=300, max_buckets=10_000)


@router.get('/invitations')
def invitations(
    view: Literal['main', 'expired'] | None = None,
    user=Depends(team_manager),
    db=Depends(get_db, scope='function'),
):
    return listing(rows(db, """WITH farm_invitations AS (
        SELECT i.id,i.email,i.role_code,i.expires_at,i.accepted_at,i.revoked_at,i.created_at,
          coalesce(sent.status,'manual') AS email_status, confirmation.status AS acceptance_email_status,
          CASE
            WHEN i.accepted_at IS NOT NULL THEN 'accepted'
            WHEN i.revoked_at IS NOT NULL THEN 'revoked'
            WHEN i.expires_at <= now() THEN 'expired'
            ELSE 'pending'
          END AS status,
          ARRAY(SELECT f.name FROM farms f WHERE f.id=ANY(i.farm_id||i.extra_farm_ids) ORDER BY f.name) AS farm_names
        FROM invitations i
        LEFT JOIN invitation_mail sent ON sent.invitation_id=i.id AND sent.kind='invitation'
        LEFT JOIN invitation_mail confirmation ON confirmation.invitation_id=i.id AND confirmation.kind='accepted'
        WHERE :farm_id=ANY(i.farm_id||i.extra_farm_ids)
      )
      SELECT * FROM farm_invitations
      WHERE CAST(:view AS text) IS NULL
         OR (:view = 'main' AND status <> 'expired')
         OR (:view = 'expired' AND status = 'expired')
      ORDER BY created_at DESC,id DESC LIMIT 100""", farm_id=farm_scope(user), view=view))


@router.post('/invitations', status_code=201)
def invite(body: InviteIn, request: Request, user=Depends(owner), db=Depends(get_db, scope='function')):
    ensure(user, 'team.invite')
    require_operation(request, db, user, body.model_dump(mode='json', exclude_unset=True))
    farm_id = farm_scope(user)
    token = secrets.token_urlsafe(40)
    ident = uuid4()
    email = body.email.lower().strip()
    target = invited_account(db, email)
    owned = {farm['id']: farm['name'] for farm in user.farms if farm['role'] == 'owner'}
    farm_ids = list(dict.fromkeys(body.farm_ids or [farm_id]))
    if not owned.keys() >= set(farm_ids):
        raise HTTPException(403, 'Selecciona solo predios activos de tu cuenta')
    current = {farm['id'] for farm in farms_for(db, target)} if target else set()
    if repeated := [owned[i] for i in farm_ids if i in current]:
        raise HTTPException(
            409,
            f"Esta persona ya tiene acceso a {', '.join(repeated)}. Invítala solo a los demás predios o modifica su perfil en Colaboradores.",
        )
    if farm_id not in farm_ids:
        farm_id = farm_ids[0]
    execute(
        db,
        "INSERT INTO invitations(id,farm_id,email,role_code,token_hash,invited_by,expires_at,extra_farm_ids) VALUES(:i,:f,:e,:r,:t,:u,now()+interval '48 hours',CAST(:x AS uuid[]))",
        i=ident,
        f=farm_id,
        x=[i for i in farm_ids if i != farm_id],
        e=email,
        r=body.role_code,
        t=invitation_hash(token),
        u=user.id,
    )
    result = {
        'id': ident, 'email': email, 'role_code': body.role_code, 'invitation_token': token,
        'delivery': 'manual', 'message': 'Copia el enlace para compartir la invitación.',
    }
    cfg = settings()
    if public := invitation_public_url(token, cfg):
        result['invitation_public_url'] = public
    if cfg.invitation_email_enabled:
        queue_invitation(db, ident, email, token)
        result.update(delivery='queued', invitation_url=invitation_url(token, cfg), message='Correo en cola de envío.')
    audit(db, user, 'invite', 'invitation', ident,
          after={'email': email, 'role': body.role_code, 'delivery': result['delivery'], 'farms': [owned[i] for i in farm_ids]})
    return result


def invited_account(db, email):
    target = db.scalar(select(User).where(User.username == email))
    if target and (not target.active or target.role == 'admin'):
        raise HTTPException(
            403,
            'Este correo pertenece a una cuenta de administración o suspendida y no puede ser colaborador. Usa otro correo para la invitación.',
        )
    return target


def enrol_context(db, token, lock=False):
    # Previsualización y aceptación comparten validaciones; solo la aceptación bloquea y consume la invitación.
    item = one(
        db,
        """SELECT i.*,f.account_id,a.active AS account_active
        FROM invitations i JOIN farms f ON f.id=i.farm_id
        JOIN owner_accounts a ON a.id=f.account_id WHERE i.token_hash IN (:t,:previous)"""
        + (' FOR UPDATE OF i' if lock else ''),
        t=invitation_hash(token),
        previous=token_hash(token),  # enlaces emitidos antes de la migración 017
    )
    if not item or item['accepted_at'] or item['revoked_at'] or item['expires_at'] <= utcnow():
        raise HTTPException(401, 'Invitación inválida o vencida')
    # Solo los predios que siguen activos en la cuenta que invitó.
    item['farms'] = rows(
        db,
        f"""SELECT f.id,f.name,f.environment FROM farms f WHERE f.id=ANY(CAST(:ids AS uuid[]))
        AND f.active AND f.account_id=:a AND {VISIBLE_FARM_ENVIRONMENT} ORDER BY f.name,f.id""",
        ids=[item['farm_id'], *item['extra_farm_ids']],
        a=item['account_id'],
        env=settings_env(),
    )
    if not item['account_active'] or not item['farms']:
        raise HTTPException(403, 'La cuenta o el predio no están disponibles')
    if settings().mirror_mode == 'replica':
        # El envío usa el UUID de la invitación: una sola aceptación web por enlace.
        sent = one(
            db,
            """SELECT r.status FROM mirror_outbox o LEFT JOIN mirror_inbox_results r ON r.outbox_id=o.id
            WHERE o.id=:i""",
            i=item['id'],
        )
        if sent:
            raise HTTPException(
                409,
                'El PC del campo no pudo activar esta invitación. Pide una nueva al dueño.'
                if sent['status'] in ('rejected', 'failed')
                else 'Tu aceptación ya se envió. Podrás iniciar sesión cuando el PC del campo la confirme.',
            )
    return item, invited_account(db, item['email'])


@router.post('/enrol/preview')
@mirror_write('local')
def preview_enrol(body: EnrolTokenIn, request: Request, db=Depends(get_db, scope='function')):
    public_origin(request)
    host = request.client.host if request.client else 'unknown'
    inv_hash = invitation_hash(body.token)
    _enrol_preview_ip_limiter.check(host)
    _enrol_preview_token_limiter.check((host, inv_hash))
    try:
        item, target = enrol_context(db, body.token)
    except HTTPException as exc:
        if exc.status_code != 429:
            _enrol_preview_ip_limiter.record(host)
            _enrol_preview_token_limiter.record((host, inv_hash))
        raise
    return {
        'email': item['email'],
        'role_code': item['role_code'],
        'farm_names': [farm['name'] for farm in item['farms']],
        'expires_at': item['expires_at'],
        'account_exists': target is not None,
    }


@router.post('/enrol', status_code=201)
@mirror_write('enrolment', sealed=('token', 'password'))
def enrol(body: EnrolIn, request: Request, db=Depends(get_db, scope='function')):
    public_origin(request)
    host = request.client.host if request.client else 'unknown'
    inv_hash = invitation_hash(body.token)
    _enrol_ip_limiter.check(host)
    _enrol_token_limiter.record((host, inv_hash))
    replica = settings().mirror_mode == 'replica'
    target = None
    try:
        item, target = enrol_context(db, body.token, lock=not replica)
        farms = item['farms']
        if target:
            _enrol_account_limiter.record((host, target.username))
            if not verify_password(target.password_hash, body.password):
                raise HTTPException(401, 'Usa la contraseña actual de tu cuenta para aceptar esta invitación')
            existing = {
                m['farm_id']
                for m in rows(db, 'SELECT farm_id FROM farm_memberships WHERE user_id=:u AND valid_to IS NULL', u=target.id)
            }
            farms = [farm for farm in farms if farm['id'] not in existing]
            if not farms:
                raise HTTPException(409, 'Ya existe una membresía en este predio')
        else:
            if len(body.password) < 12:
                raise HTTPException(422, 'La contraseña nueva requiere al menos 12 caracteres')
            if not body.full_name or not body.full_name.strip():
                raise HTTPException(422, 'Indica tu nombre completo para crear la cuenta')
    except HTTPException as exc:
        if exc.status_code != 429:
            _enrol_ip_limiter.record(host)
        raise
    _enrol_token_limiter.clear((host, inv_hash))
    if target:
        _enrol_account_limiter.clear((host, target.username))
    if replica:
        return queue_write(request, db, SimpleNamespace(id=None, farm_id=item['farm_id'], role=None), body, ident=item['id'])
    if not target:
        # El predio de inicio debe ser del entorno: el de demostración no permite iniciar sesión por sí solo.
        home = next((farm['id'] for farm in farms if farm['environment'] == settings_env()), None)
        target = User(
            id=uuid4(), username=item['email'], email=item['email'], full_name=body.full_name.strip(),
            password_hash=hash_password(body.password), role=item['role_code'], farm_id=home, active=True,
        )
        db.add(target)
        db.flush()
    for farm in farms:
        execute(
            db,
            'INSERT INTO farm_memberships(id,farm_id,user_id,role_code,granted_by,valid_from) VALUES(:i,:f,:u,:r,:g,now())',
            i=uuid4(), f=farm['id'], u=target.id, r=item['role_code'], g=item['invited_by'],
        )
        audit(db, SimpleNamespace(id=target.id, farm_id=farm['id']), 'accept_invitation', 'membership', target.id)
    execute(db, 'UPDATE invitations SET accepted_at=now(),accepted_user_id=:u WHERE id=:i', u=target.id, i=item['id'])
    notify(db, item['farm_id'], item['invited_by'], f'{target.full_name} aceptó la invitación')
    if settings().invitation_email_enabled:
        queue_acceptance(db, item)
    return {'enrolled': True, 'username': target.username}


@router.get('/memberships')
def members(user=Depends(team_manager), db=Depends(get_db, scope='function')):
    return listing(rows(
        db,
        "SELECT m.*,u.full_name,u.email,u.username,(m.valid_to IS NULL OR m.valid_to>now()) AND m.valid_from<=now() AS active FROM farm_memberships m JOIN users u ON u.id=m.user_id WHERE m.farm_id=:f ORDER BY m.valid_from DESC LIMIT 100",
        f=farm_scope(user),
    ))


@router.patch('/memberships/{ident}')
def update_member(ident: UUID, body: MembershipPatch, request: Request, user=Depends(owner), db=Depends(get_db, scope='function')):
    require_operation(request, db, user, body.model_dump(mode='json', exclude_unset=True))
    member = access.record(db, 'farm_memberships', ident, user, True)
    if member['role_code'] == 'owner' or member['user_id'] == user.id:
        raise HTTPException(403, 'Este formulario no modifica al dueño')
    if member['valid_to'] is not None:
        raise HTTPException(409, 'Membresía cerrada; envía una nueva invitación')
    execute(db, 'UPDATE farm_memberships SET valid_to=now() WHERE id=:i', i=ident)
    execute(db, 'UPDATE trust_grants SET valid_to=now() WHERE membership_id=:i AND valid_to IS NULL', i=ident)
    if body.active is not False:
        execute(
            db,
            'INSERT INTO farm_memberships(id,farm_id,user_id,role_code,granted_by,valid_from) VALUES(:i,:f,:u,:r,:g,now())',
            i=uuid4(), f=member['farm_id'], u=member['user_id'], r=body.role_code or member['role_code'], g=user.id,
        )
    audit(db, user, 'membership_update', 'membership', ident, after=body.model_dump(exclude_unset=True))
    return {'id': ident, 'active': body.active is not False}


@router.get('/trust')
def trust(user=Depends(owner), db=Depends(get_db, scope='function')):
    return listing(rows(
        db,
        "SELECT t.*,u.full_name,u.email,t.valid_to AS revoked_at FROM trust_grants t JOIN farm_memberships m ON m.id=t.membership_id JOIN users u ON u.id=m.user_id WHERE t.farm_id=:f ORDER BY t.valid_from DESC LIMIT 100",
        f=farm_scope(user),
    ))


@router.post('/trust', status_code=201)
def grant(body: TrustIn, request: Request, user=Depends(owner), db=Depends(get_db, scope='function')):
    require_operation(request, db, user, body.model_dump(mode='json', exclude_unset=True))
    member = access.record(db, 'farm_memberships', body.membership_id, user, True)
    if member['role_code'] not in ('worker', 'operator') or member['valid_to'] is not None:
        raise HTTPException(422, 'Selecciona un trabajador con membresía vigente')
    ident = uuid4()
    execute(
        db,
        'INSERT INTO trust_grants(id,farm_id,membership_id,action,granted_by) VALUES(:i,:f,:m,:a,:u)',
        i=ident, f=user.farm_id, m=body.membership_id, a=body.action, u=user.id,
    )
    audit(db, user, 'trust_granted', 'trust_grant', ident, after=body.model_dump(mode='json'))
    notify(db, user.farm_id, member['user_id'], 'Se habilitó aplicación directa para ' + body.action)
    return {'id': ident, **body.model_dump()}


@router.delete('/trust/{ident}', status_code=204)
def revoke(ident: UUID, request: Request, user=Depends(owner), db=Depends(get_db, scope='function')):
    require_operation(request, db, user, {})
    item = access.record(db, 'trust_grants', ident, user, True)
    if item['valid_to'] is None:
        execute(db, 'UPDATE trust_grants SET valid_to=now() WHERE id=:i', i=ident)
    audit(db, user, 'trust_revoked', 'trust_grant', ident)
