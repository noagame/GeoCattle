"""Registro de auditoría: la única forma de anotar «quién hizo qué».

``record`` arma siempre la misma fila. Completa por su cuenta lo que el llamador no
debe decidir:

- ``account_id``: la cuenta dueña del predio, o ``NULL`` sin predio.
- ``actor_kind``: ``user`` cuando hay un actor y ``service`` cuando actúa el sistema.
- La tabla: en la réplica escribe en ``mirror_audit_log``, porque ``audit_log`` llega
  replicada del PC del campo.

``immediate=True`` inserta en el acto con SQL, para los handlers que trabajan con SQL
directo. ``immediate=False`` agrega la fila a la sesión ORM y se escribe con el resto de
la transacción. La fila resultante es la misma; solo cambia el momento de escritura.
``audit_log`` es inmutable: las correcciones se registran como filas nuevas.
"""
import json
from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import select, text

from .models import Audit, Farm
from .settings import settings


def _plain(value):
    """JSON con UUID, fechas y decimales convertidos a texto."""
    return None if value is None else json.loads(json.dumps(value, default=str))


def _encoded(value):
    return None if value is None else json.dumps(value, default=str)


def record(db, *, farm_id, actor_id, object_type, object_id, action, before=None, after=None, immediate=True):
    if settings().mirror_mode == 'replica':
        db.execute(text("""INSERT INTO mirror_audit_log(id,actor_id,farm_id,action,object_type,object_id,after)
            VALUES(:i,:u,:f,:c,:k,:o,CAST(:v AS jsonb))"""),
            {'i': uuid4(), 'u': actor_id, 'f': farm_id, 'c': action, 'k': object_type,
             'o': str(object_id), 'v': _encoded(after)})
        return
    actor_kind = 'user' if actor_id else 'service'
    if immediate:
        db.execute(text("""INSERT INTO audit_log(id,farm_id,account_id,actor_id,actor_kind,object_type,object_id,action,at,before,after)
            VALUES(:i,:f,(SELECT account_id FROM farms WHERE id=:f),:u,:kind,:k,:o,:c,now(),CAST(:b AS jsonb),CAST(:v AS jsonb))"""),
            {'i': uuid4(), 'f': farm_id, 'u': actor_id, 'kind': actor_kind, 'k': object_type, 'o': str(object_id),
             'c': action, 'b': _encoded(before), 'v': _encoded(after)})
        return
    account = select(Farm.account_id).where(Farm.id == farm_id).scalar_subquery() if farm_id else None
    db.add(Audit(id=uuid4(), farm_id=farm_id, account_id=account, actor_id=actor_id, actor_kind=actor_kind,
                 object_type=object_type, object_id=str(object_id), action=action,
                 before=_plain(before), after=_plain(after)))


def append_audit(db, farm_id, actor, kind, obj, action, before=None, after=None):
    """Adaptador ORM de las rutas v1, del dominio y del worker."""
    record(db, farm_id=farm_id, actor_id=actor, object_type=kind, object_id=obj, action=action,
           before=before, after=after, immediate=False)


def audit(db, user, action, kind, ident=None, before=None, after=None):
    """Adaptador de las rutas V3: el actor y su predio activo vienen de la sesión."""
    record(db, farm_id=getattr(user, 'farm_id', None), actor_id=user.id, object_type=kind,
           object_id=ident or user.id, action=action, before=before, after=after)


def global_audit(db, user, *args, **kwargs):
    """Acción de plataforma, sin predio."""
    audit(db, SimpleNamespace(id=user.id, farm_id=None), *args, **kwargs)
