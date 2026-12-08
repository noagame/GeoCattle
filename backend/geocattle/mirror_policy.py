"""Política del espejo: qué escrituras acepta la réplica y cómo las reproduce el PC.

Cada ruta de escritura declara su comportamiento junto a su definición con
``@mirror_write(destino)``. La tabla método+ruta → destino se deriva de las rutas
montadas en la aplicación, así que renombrar una ruta no la deja fuera del espejo.

Destinos:
- ``local``: la réplica la atiende con sus tablas locales (sesión, avisos leídos).
- ``admin_order``: orden del administrador de plataforma que se encola.
- ``change``: cambio del rebaño; el tipo final depende del rol y la acción.
- ``draft_revision``: borrador del veterinario.
- ``support_request``: solicitud de soporte de cualquier cuenta.
- ``enrolment``: aceptación de una invitación, sin sesión; la autoriza el token del enlace.

Las escrituras sin declaración se rechazan en la réplica con ``WRITE_DENIED``.
"""
import base64
import hashlib
from dataclasses import dataclass
from uuid import UUID

from cryptography.fernet import Fernet, InvalidToken

from .settings import settings


V3 = '/api/v1/v3'
CHANGES = V3 + '/changes'
DRAFTS = V3 + '/drafts'
CREATE_OWNER = V3 + '/admin/owners'
SUPPORT_REQUESTS = '/api/v1/auth/support-requests'
CHANGE_ACTIONS = frozenset({'animal_profile', 'health_record', 'health_schedule'})
WRITE_DENIED = 'Este cambio se registra en el PC del campo'
TARGETS = frozenset({'local', 'admin_order', 'change', 'draft_revision', 'support_request', 'enrolment'})


@dataclass(frozen=True)
class MirrorWrite:
    target: str
    sealed: tuple = ()  # Campos que viajan cifrados en la cola durable.


def mirror_write(target, *, sealed=()):
    """Declara el comportamiento de la ruta en la réplica."""
    if target not in TARGETS:
        raise ValueError(f'Destino de espejo desconocido: {target}')

    def mark(endpoint):
        endpoint.mirror_write = MirrorWrite(target, tuple(sealed))
        return endpoint

    return mark


def declared(endpoint):
    return getattr(endpoint, 'mirror_write', None)


_table = None


def api_routes(routes):
    """Rutas FastAPI montadas, también dentro de routers incluidos sin copiar sus rutas."""
    from fastapi.routing import APIRoute
    for route in routes:
        if isinstance(route, APIRoute):
            yield route
        nested = getattr(route, 'original_router', None)
        if nested is not None:
            yield from api_routes(nested.routes)


def route_table(app=None):
    """[(método, plantilla, expresión, parámetros, declaración)] de las rutas declaradas."""
    global _table
    if app is None:
        if _table is not None:
            return _table
        from .main import app
    table = [(method, route.path, route.path_regex, tuple(route.param_convertors), declared(route.endpoint))
             for route in api_routes(app.routes) if declared(route.endpoint)
             for method in sorted(route.methods)]
    _table = table
    return table


def write_declaration(method, path):
    for route_method, _template, regex, params, declaration in route_table():
        match = regex.match(path) if route_method == method else None
        if match:
            try:
                for name in params:
                    UUID(match[name])
            except ValueError:
                return None
            return declaration
    return None


def write_target(method, path):
    declaration = write_declaration(method, path)
    return declaration.target if declaration else None


def kind_for(target, body, *, platform_admin, veterinarian):
    """Tipo de envío para la cola, o ``None`` si este actor no puede encolarlo."""
    if target == 'change':
        if body.get('device_id') or body.get('action') == 'battery_replacement':
            return None
        if platform_admin:
            return 'admin_order'
        action = body.get('action')
        if veterinarian and isinstance(action, str) and action in CHANGE_ACTIONS:
            return 'remote_change'
    if target == 'admin_order' and platform_admin:
        return target
    if target == 'draft_revision' and veterinarian:
        return target
    if target in ('support_request', 'enrolment'):
        return target
    return None


def write_kind(method, path, body, *, platform_admin, veterinarian):
    return kind_for(write_target(method, path), body, platform_admin=platform_admin, veterinarian=veterinarian)


def kind_enabled(kind):
    config = settings()
    return config.mirror_remote_admin if kind == 'admin_order' else config.mirror_remote_changes


def owner_password_cipher():
    key = hashlib.sha256(b'geocattle-mirror-owner-password:' + settings().mirror_sync_key.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def seal(declaration, payload):
    """Cifra los campos protegidos antes de guardarlos en la cola durable."""
    sealed = {field: owner_password_cipher().encrypt(payload[field].encode()).decode('ascii')
              for field in declaration.sealed if field in payload}
    return {**payload, **sealed}


def unseal(declaration, body):
    """Descifra en el PC los campos protegidos; ``ValueError`` si no son válidos."""
    try:
        opened = {field: owner_password_cipher().decrypt(body[field].encode('ascii')).decode()
                  for field in declaration.sealed}
    except (InvalidToken, KeyError, AttributeError, UnicodeError):
        raise ValueError('Campo protegido inválido') from None
    return {**body, **opened}
