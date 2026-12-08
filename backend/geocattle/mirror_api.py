"""Replica write queue, field inbox, and mirror status endpoints."""
import json
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from .db import get_db
from .mirror_policy import WRITE_DENIED, declared, kind_enabled, kind_for, seal, write_target
from .mirror_tables import SUBSCRIPTION
from .models import utcnow
from .farm_access import is_platform_admin, platform_admin
from .security import current_user, matches_secret_header
from .settings import settings
from .v3_security import audit, execute, one, rows


router = APIRouter(prefix='/api/v1/mirror', tags=['Modo espejo'])
FIELD_TIMEOUT = timedelta(seconds=60)


def blocks_write(request):
    path = request.url.path
    return (settings().mirror_mode == 'replica'
            and (path == '/api' or path.startswith('/api/'))
            and request.method not in ('GET', 'HEAD', 'OPTIONS')
            and write_target(request.method, path) is None)


def previous_change(db, user, path, payload):
    key = payload['idempotency_key']
    execute(db, 'SELECT pg_advisory_xact_lock(hashtextextended(:key,0))',
            key=f'geocattle:mirror-change:{user.id}:{key}')
    previous = one(db, """SELECT id,farm_id,body FROM mirror_outbox
        WHERE actor_id=:u AND method='POST' AND path=:p AND body->>'idempotency_key'=:k
        ORDER BY created_at,id LIMIT 1""", u=user.id, p=path, k=key)
    if previous is not None and (previous['farm_id'] != user.farm_id or previous['body'] != payload):
        raise HTTPException(409, 'La clave de idempotencia ya representa otra operación')
    return previous


def queue_write(request, db, user, body, *, ident=None):
    config = settings()
    if config.mirror_mode != 'replica':
        return None
    payload = body if isinstance(body, dict) else body.model_dump(mode='json', exclude_unset=True)
    method, path = request.method, request.url.path
    # La ruta atendida declara su destino con @mirror_write; sin declaración no se encola.
    declaration = declared(request.scope.get('endpoint'))
    target = declaration.target if declaration else None
    kind = kind_for(target, payload, platform_admin=is_platform_admin(user),
                    veterinarian=user.role == 'veterinarian' and user.farm_id is not None)
    if kind is None or not kind_enabled(kind):
        raise HTTPException(403, WRITE_DENIED)
    previous = previous_change(db, user, path, payload) if target == 'change' else None
    if previous is not None:
        return JSONResponse(status_code=202, content={'queued': True, 'outbox_id': str(previous['id']), 'status': 'queued'})
    ident = ident or uuid4()
    # Los campos protegidos (contraseñas y enlaces de invitación) no quedan en claro en la cola ni en la auditoría.
    payload = seal(declaration, payload)
    try:
        encoded = json.dumps(payload, allow_nan=False)
    except (TypeError, ValueError):
        raise HTTPException(422, 'El envío requiere un objeto JSON válido') from None
    farm_id = None if kind == 'support_request' else user.farm_id
    execute(db, """INSERT INTO mirror_outbox(id,kind,actor_id,farm_id,method,path,body,created_at)
        VALUES(:i,:k,:u,:f,:m,:p,CAST(:b AS jsonb),clock_timestamp())""", i=ident, k=kind, u=user.id, f=farm_id,
        m=method, p=path, b=encoded)
    audit(db, SimpleNamespace(id=user.id, farm_id=farm_id), 'mirror_queued', 'mirror_outbox', ident,
          after={'kind': kind, 'method': method, 'path': path})
    return JSONResponse(status_code=202, content={'queued': True, 'outbox_id': str(ident), 'status': 'queued'})


def heartbeat(db):
    return one(db, 'SELECT * FROM mirror_heartbeat WHERE source=:source', source=settings().mirror_source)


def info_body(config, pulse):
    if config.mirror_mode == 'off':
        return {'mode': 'off'}
    at = pulse['at'] if pulse else None
    return {'mode': config.mirror_mode, 'source_environment': config.visible_farm_environment,
            'heartbeat_at': at, 'field_online': at is not None and utcnow() - at < FIELD_TIMEOUT}


@router.get('/info')
def info(_user=Depends(current_user), db=Depends(get_db, scope='function')):
    config = settings()
    return info_body(config, heartbeat(db) if config.mirror_mode != 'off' else None)


@router.get('/submissions')
def submissions(limit: int = Query(100, ge=1, le=100), offset: int = Query(0, ge=0),
                user=Depends(current_user), db=Depends(get_db, scope='function')):
    if settings().mirror_mode != 'replica':
        return {'items': [], 'total': 0}
    # Una solicitud pendiente del dueño refleja después su decisión replicada desde el PC.
    items = rows(db, """SELECT o.id AS outbox_id,o.kind,o.farm_id,o.method,o.path,o.created_at,o.delivered_at,
        CASE WHEN d.decision='approved' THEN 'applied' WHEN d.decision='rejected' THEN 'rejected'
             ELSE coalesce(r.status,o.status) END AS status,
        r.http_status,
        CASE WHEN d.reason IS NOT NULL THEN coalesce(r.result,'{}'::jsonb) || jsonb_build_object('reason',d.reason)
             ELSE r.result END AS result,
        coalesce(d.created_at,r.applied_at) AS applied_at
        FROM mirror_outbox o LEFT JOIN mirror_inbox_results r ON r.outbox_id=o.id
        LEFT JOIN LATERAL (SELECT CASE WHEN r.kind='draft_revision' THEN r.result->>'request_id'
                                     ELSE r.result->>'id' END AS id) change ON r.status='pending_owner'
        LEFT JOIN change_decisions d ON d.request_id=CASE WHEN change.id ~ '^[0-9a-f-]{36}$' THEN change.id::uuid END
        WHERE o.actor_id=:u
        ORDER BY o.created_at DESC,o.id DESC LIMIT :limit OFFSET :offset""", u=user.id, limit=limit, offset=offset)
    total = one(db, 'SELECT count(*) AS n FROM mirror_outbox WHERE actor_id=:u', u=user.id)['n']
    return {'items': items, 'total': total}


@router.get('/status')
def status(user=Depends(platform_admin), db=Depends(get_db, scope='function')):
    config = settings()
    pulse = heartbeat(db) if config.mirror_mode != 'off' else None
    subscription = None
    counts = {}
    if config.mirror_mode == 'replica':
        counts = {row['status']: row['n'] for row in rows(db, """SELECT coalesce(r.status,o.status) AS status,count(*) AS n
            FROM mirror_outbox o LEFT JOIN mirror_inbox_results r ON r.outbox_id=o.id GROUP BY 1""")}
        if one(db, "SELECT has_table_privilege('pg_catalog.pg_stat_subscription','SELECT') AS visible")['visible']:
            subscription = one(db, """SELECT received_lsn::text,latest_end_lsn::text,last_msg_receipt_time,latest_end_time,
                CASE WHEN latest_end_time IS NOT NULL THEN greatest(0,extract(epoch FROM now()-latest_end_time)) END AS lag_seconds
                FROM pg_catalog.pg_stat_subscription WHERE subname=:s AND relid IS NULL
                  AND (received_lsn IS NOT NULL OR last_msg_send_time IS NOT NULL) LIMIT 1""", s=SUBSCRIPTION)
    return {**info_body(config, pulse), 'heartbeat': pulse, 'submission_counts': counts,
            'subscription': subscription}


@router.get('/connections')
def connections(limit: int = Query(25, ge=1, le=100), offset: int = Query(0, ge=0),
                _user=Depends(platform_admin), db=Depends(get_db, scope='function')):
    config = settings()
    if config.mirror_mode != 'replica':
        return {'items': [], 'total': 0, 'first_received_at': None}
    # El período vigente sigue abierto: solo tiene desconexión cuando vence el plazo sin recibir datos.
    items = rows(db, """WITH periods AS (
        SELECT started_at,last_received_at,lead(started_at) OVER (ORDER BY started_at) AS reconnected_at
        FROM mirror_connections WHERE source=:source
    ), states AS (
        SELECT *,reconnected_at IS NULL AND now()-last_received_at<:timeout AS online FROM periods
    ) SELECT started_at,last_received_at,online,reconnected_at,
        CASE WHEN NOT online THEN last_received_at END AS disconnected_at,
        extract(epoch FROM last_received_at-started_at)::float8 AS connected_seconds,
        CASE WHEN NOT online THEN extract(epoch FROM coalesce(reconnected_at,now())-last_received_at)::float8 END
            AS disconnected_seconds
        FROM states ORDER BY started_at DESC LIMIT :limit OFFSET :offset""",
                 source=config.mirror_source, timeout=FIELD_TIMEOUT, limit=limit, offset=offset)
    summary = one(db, """SELECT count(*) AS total,min(started_at) AS first_received_at
        FROM mirror_connections WHERE source=:source""", source=config.mirror_source)
    return {'items': items, **summary}


@router.get('/inbox')
def inbox(request: Request, limit: int = Query(50, ge=1, le=100), db=Depends(get_db, scope='function')):
    config = settings()
    if config.mirror_mode != 'replica':
        raise HTTPException(404, 'Bandeja espejo no disponible')
    if not matches_secret_header(request, 'X-Mirror-Key', config.mirror_sync_key):
        raise HTTPException(401, 'Credencial de sincronización inválida')
    # Con el resultado ya replicado, la bandeja no necesita conservar los secretos cifrados.
    execute(db, """UPDATE mirror_outbox o SET body=o.body-'password'-'token'
        WHERE o.body ?| ARRAY['password','token']
          AND EXISTS (SELECT 1 FROM mirror_inbox_results r WHERE r.outbox_id=o.id)""")
    items = rows(db, """WITH pending AS (
        SELECT o.id FROM mirror_outbox o
        WHERE NOT EXISTS (SELECT 1 FROM mirror_inbox_results r WHERE r.outbox_id=o.id)
        ORDER BY o.created_at,o.id LIMIT :limit FOR UPDATE OF o SKIP LOCKED
    ), delivered AS (
        UPDATE mirror_outbox o SET status='delivered',delivered_at=coalesce(o.delivered_at,now()),attempts=o.attempts+1
        FROM pending p WHERE o.id=p.id RETURNING o.id,o.kind,o.actor_id,o.farm_id,o.method,o.path,o.body,o.created_at
    ) SELECT * FROM delivered ORDER BY created_at,id""", limit=limit)
    return {'items': items}
