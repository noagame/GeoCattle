"""Punto de entrada FastAPI, middleware de seguridad/métricas y montaje de routers."""
import logging
import secrets
import time
from collections import OrderedDict, deque
from threading import Lock
from uuid import uuid4

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError, OperationalError, TimeoutError as DatabaseTimeout
from starlette.datastructures import Headers
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

from .db import get_db
from .field_api import (
    action as action,
    assign_pasture as assign_pasture,
    create_sector as create_sector,
    router as field_router,
)
from .field_reports_api import (
    create_maintenance as create_maintenance,
    router as field_reports_router,
)
from .hardware_api import capture_router, router as hardware_router
from .herd_api import (
    assign as assign,
    close_assignment as close_assignment,
    router as herd_router,
)
from .mirror_api import blocks_write, router as mirror_router
from .mirror_drafts import router as drafts_router
from .mirror_policy import WRITE_DENIED, mirror_write
from .mirror_replay import replay_for
from .models import Farm, User, utcnow
from .report_exports import EXPORT_LIMIT as EXPORT_LIMIT
from .schemas import LoginIn
from .security import admin_login_requires_mfa, current_user, hash_password, verify_password
from .settings import settings
from .v3_account import router as account_auth_router
from .v3_animal_reports import router as animal_reports_router
from .v3_api import router as v3_router
from .v3_auth import issue_session, router as auth_v3_router
from .v3_changes import router as v3_changes_router
from .v3_device_candidates import router as device_candidates_router
from .v3_gateway_candidates import router as gateway_candidates_router
from .v3_gateways import router as v3_gateways_router
from .v3_notices import router as v3_notices_router
from .v3_operation_auth import router as operation_auth_router
from .v3_owner_exports import router as owner_exports_router
from .v3_security import create_challenge, lock_identity, one, user_json
from .v3_team import router as v3_team_router

api_docs_enabled = settings().app_env != 'production'
app = FastAPI(
    title='GeoCattle API',
    version='0.1.0',
    docs_url='/api/docs' if api_docs_enabled else None,
    openapi_url='/api/openapi.json' if api_docs_enabled else None,
    redoc_url=None,
)

MAX_REQUEST_BODY_BYTES = 2 * 1024 * 1024


class RequestBodyLimit:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return

        detail = 'El cuerpo de la solicitud supera el límite de 2 MiB'
        length = Headers(scope=scope).get('content-length')
        if length is not None:
            try:
                content_length = int(length)
            except ValueError:
                await JSONResponse({'detail': 'Encabezado Content-Length inválido'}, status_code=400)(scope, receive, send)
                return
            if content_length < 0:
                await JSONResponse({'detail': 'Encabezado Content-Length inválido'}, status_code=400)(scope, receive, send)
                return
            if content_length > MAX_REQUEST_BODY_BYTES:
                await JSONResponse({'detail': detail}, status_code=413)(scope, receive, send)
                return

        received = 0

        async def limited_receive():
            nonlocal received
            message = await receive()
            if message['type'] == 'http.request':
                received += len(message.get('body', b''))
                if received > MAX_REQUEST_BODY_BYTES:
                    raise HTTPException(413, detail)
            return message

        await self.app(scope, limited_receive, send)


app.add_middleware(RequestBodyLimit)


@app.middleware('http')
async def replica_write_policy(request, call_next):
    if blocks_write(request):
        return JSONResponse(status_code=403, content={'detail': WRITE_DENIED})
    return await call_next(request)


app.add_middleware(
    CORSMiddleware,
    allow_origins=[s.strip() for s in settings().allowed_origins.split(',')],
    allow_credentials=True,
    allow_methods=['GET', 'POST', 'PATCH', 'PUT', 'DELETE'],
    allow_headers=['Content-Type', 'X-CSRF-Token', 'X-Operation-Token'],
)
allowed_hosts = [host.strip() for host in settings().allowed_hosts.split(',') if host.strip()]
if allowed_hosts:
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts, www_redirect=False)

api = APIRouter(prefix='/api/v1')
MAX_LOGIN_ATTEMPT_BUCKETS = 10_000
login_attempts: OrderedDict[tuple[str, str], deque[float]] = OrderedDict()
login_attempts_lock = Lock()
dummy_hash = hash_password(secrets.token_urlsafe(32))


@app.exception_handler(IntegrityError)
async def integrity_error(request, exc):
    return JSONResponse(
        status_code=409,
        content={'detail': 'Conflicto de identidad, versión, geometría o intervalo temporal; no se guardaron cambios'},
    )


@app.exception_handler(OperationalError)
@app.exception_handler(DatabaseTimeout)
async def unavailable(request, exc):
    return JSONResponse(status_code=503, content={'detail': 'Base de datos temporalmente no disponible'})


@app.exception_handler(RequestValidationError)
async def validation_error(request, exc):
    errors = ['.'.join(str(x) for x in e['loc']) + ': ' + e['msg'] for e in exc.errors()]
    return JSONResponse(status_code=422, content={'detail': '; '.join(errors)})


def _safe_content_length(headers) -> int:
    # Encabezados malformados ya rechazados en el middleware no deben fallar al registrar métricas.
    try:
        return max(0, int(headers.get('content-length', '0')))
    except ValueError:
        return 0


def persist_request_metrics(request, response, elapsed_ms):
    # Importación diferida para respetar reemplazos de SessionLocal/execute en tiempo de ejecución y pruebas.
    from .db import SessionLocal
    from .v3_security import execute

    actor = getattr(request.state, 'actor', None)
    with SessionLocal.begin() as metrics_db:
        execute(
            metrics_db,
            'INSERT INTO request_metrics(id,account_id,farm_id,actor_id,request_id,method,route_template,status_code,duration_ms,request_bytes,response_bytes) VALUES(:i,(SELECT account_id FROM farms WHERE id=:f),:f,:u,:r,:m,:p,:s,:d,:b,:o)',
            i=uuid4(),
            f=getattr(actor, 'farm_id', None),
            u=getattr(actor, 'id', None),
            r=request.state.request_id,
            m=request.method,
            p=getattr(request.scope.get('route'), 'path', 'unmatched'),
            s=response.status_code,
            d=elapsed_ms,
            b=_safe_content_length(request.headers),
            o=_safe_content_length(response.headers),
        )


@app.middleware('http')
async def security_headers(request, call_next):
    request.state.started = time.monotonic()
    request.state.request_id = secrets.token_hex(12)
    response = await call_next(request)
    response.headers['X-Request-ID'] = request.state.request_id
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Cache-Control'] = 'no-store'
    # Omite escribir métricas sincrónicas en /health para evitar presión de pool en sondas frecuentes.
    if replay_for(request) is not None or request.url.path == '/api/v1/health':
        return response
    if getattr(app.state, 'native_local_app', False) and request.url.path.startswith(('/mapa-local/satelite/', '/mapa-local/osm/')):
        if response.status_code == 200 and request.url.path.endswith(('.webp', '.png')):
            response.headers['Cache-Control'] = 'public, max-age=86400'
        return response
    try:
        elapsed_ms = max(0, (time.monotonic() - request.state.started) * 1000)
        await run_in_threadpool(persist_request_metrics, request, response, elapsed_ms)
    except Exception:
        logging.getLogger('geocattle.metrics').warning('Métrica no persistida; revisar conexión/configuración de observabilidad')
    return response


@api.get('/health')
def health(db=Depends(get_db, scope='function')):
    db.execute(text('SELECT 1'))
    return {'status': 'ok', 'environment': settings().app_env, 'database': 'postgresql-postgis'}


@api.post('/auth/login')
@mirror_write('local')
def login(body: LoginIn, request: Request, response: Response, db=Depends(get_db, scope='function')):
    origin = request.headers.get('origin')
    if origin and origin not in {s.strip() for s in settings().allowed_origins.split(',')}:
        raise HTTPException(403, 'Origen no autorizado')
    key = (request.client.host if request.client else 'unknown', body.username.lower())
    with login_attempts_lock:
        now = time.monotonic()
        cutoff = now - 300
        while login_attempts:
            oldest = next(iter(login_attempts))
            if login_attempts[oldest][-1] >= cutoff:
                break
            del login_attempts[oldest]
        if key not in login_attempts:
            while len(login_attempts) >= MAX_LOGIN_ATTEMPT_BUCKETS:
                login_attempts.popitem(last=False)
        attempts = login_attempts.setdefault(key, deque())
        while attempts and attempts[0] < cutoff:
            attempts.popleft()
        if len(attempts) >= 10:
            raise HTTPException(429, 'Demasiados intentos; espere cinco minutos')
        attempts.append(now)
        login_attempts.move_to_end(key)
    user = db.scalar(select(User).where(User.username == body.username.lower()))
    valid = verify_password(user.password_hash if user else dummy_hash, body.password)
    if not valid or not user or not user.active:
        raise HTTPException(401, 'Credenciales inválidas')
    if user.farm_id:
        home = db.get(Farm, user.farm_id)
        if not home or home.environment != settings().visible_farm_environment:
            raise HTTPException(403, 'Cuenta de otro entorno')
    # Serializa la emisión de sesión o desafío frente a cambios simultáneos de credenciales.
    password_hash = user.password_hash
    lock_identity(db, user.id)
    db.refresh(user)
    if not user.active or user.password_hash != password_hash:
        raise HTTPException(401, 'Credenciales inválidas')
    if user.mfa_enrollment_required or (user.role == 'admin' and admin_login_requires_mfa(request)):
        factor = one(
            db,
            "SELECT id FROM mfa_factors WHERE user_id=:u AND kind='totp' AND verified_at IS NOT NULL AND revoked_at IS NULL ORDER BY created_at DESC,id DESC LIMIT 1",
            u=user.id,
        )
        if settings().mirror_mode == 'replica' and (not factor or user.mfa_enrollment_required):
            raise HTTPException(
                403,
                'Tu cuenta necesita un autenticador para entrar a la web. Actívalo iniciando sesión por la red local del predio o desde Mi perfil en el PC del campo',
            )
        return create_challenge(db, user, 'login' if factor else 'mfa_setup', setup=not bool(factor), factor_id=factor['id'] if factor else None)
    with login_attempts_lock:
        if login_attempts.get(key) is attempts:
            del login_attempts[key]
    return issue_session(db, user, response)


@api.get('/auth/me')
def me(request: Request, user=Depends(current_user)):
    return {'user': user_json(user), 'csrf_token': request.state.session.csrf_token}


@api.post('/auth/logout', status_code=204)
@mirror_write('local')
def logout(request: Request, response: Response, user=Depends(current_user), db=Depends(get_db, scope='function')):
    request.state.session.revoked_at = utcnow()
    response.delete_cookie('geocattle_session', path='/', httponly=True, secure=settings().cookie_secure, samesite='lax')


app.include_router(api)
app.include_router(herd_router)
app.include_router(field_router)
app.include_router(field_reports_router)
app.include_router(auth_v3_router)
app.include_router(operation_auth_router)
app.include_router(account_auth_router)
app.include_router(v3_router)
app.include_router(v3_team_router)
app.include_router(v3_changes_router)
app.include_router(v3_gateways_router)
app.include_router(v3_notices_router)
app.include_router(mirror_router)
app.include_router(drafts_router)
app.include_router(device_candidates_router)
app.include_router(gateway_candidates_router)
app.include_router(hardware_router)
app.include_router(capture_router)
app.include_router(animal_reports_router)
app.include_router(owner_exports_router)
