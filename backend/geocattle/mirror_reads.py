"""Marcas de lectura de avisos en la réplica.

La réplica recibe ``notifications`` por replicación lógica y no puede escribir en esa
tabla. Guarda las lecturas en ``mirror_notification_reads`` y las combina al consultar.
Fuera de la réplica las consultas usan la tabla original. Los handlers usan estas
funciones y no preguntan por el modo espejo.
"""
from fastapi import HTTPException

from .settings import settings
from .v3_security import execute, one


def _replica():
    return settings().mirror_mode == 'replica'


def notice_source():
    """(FROM ... WHERE con :u y :f, expresión de leído, expresión de estado) para avisos personales."""
    if _replica():
        return (" FROM notifications n LEFT JOIN mirror_notification_reads r ON r.notification_id=n.id"
                " AND r.user_id=:u WHERE n.recipient_id=:u AND n.farm_id=:f", 'coalesce(n.read_at,r.read_at)',
                "CASE WHEN r.read_at IS NULL THEN n.status ELSE 'read' END")
    return ' FROM notifications n WHERE n.recipient_id=:u AND n.farm_id=:f', 'n.read_at', 'n.status'


def mark_notice_read(db, ident, user_id, farm_id):
    if _replica():
        if not one(db, 'SELECT id FROM notifications WHERE id=:i AND recipient_id=:u AND farm_id=:f',
                   i=ident, u=user_id, f=farm_id):
            raise HTTPException(403, 'Notificación no autorizada')
        execute(db, """INSERT INTO mirror_notification_reads(notification_id,user_id) VALUES(:i,:u)
            ON CONFLICT DO NOTHING""", i=ident, u=user_id)
        return
    result = execute(db, "UPDATE notifications SET status='read',read_at=now() WHERE id=:i AND recipient_id=:u AND farm_id=:f",
                     i=ident, u=user_id, f=farm_id)
    if result.rowcount != 1:
        raise HTTPException(403, 'Notificación no autorizada')


def replica_read_ids(db, user_id, notice_ids):
    """Avisos que el usuario marcó como leídos en la réplica; vacío fuera de ella."""
    if not notice_ids or not _replica():
        return set()
    from sqlalchemy import text
    return set(db.scalars(text('SELECT notification_id FROM mirror_notification_reads WHERE user_id=:u AND notification_id=ANY(:ids)'),
                          {'u': user_id, 'ids': list(notice_ids)}))
