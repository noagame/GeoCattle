"""Avisos internos V3, conteos de actividad y recordatorios sanitarios."""
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy import text

from . import change_requests as change_rules
from .db import get_db
from .farm_access import can, farm_scope, is_platform_admin
from .mirror_policy import mirror_write
from .mirror_reads import mark_notice_read, notice_source
from .security import current_user
from .v3_security import execute, one, rows

router = APIRouter(prefix='/api/v1/v3', tags=['Role workspaces V3'])


@router.get('/notifications')
def notifications(
    unread: bool = False,
    limit: int = Query(100, ge=1, le=100),
    offset: int = Query(0, ge=0),
    user=Depends(current_user),
    db=Depends(get_db, scope='function'),
):
    source, read_at, status = notice_source()
    if unread:
        source += f' AND {read_at} IS NULL'
    params = {'u': user.id, 'f': farm_scope(user)}
    items = rows(
        db,
        f"""SELECT n.id,n.message,n.channel,{status} AS status,
        {read_at} AS read_at,n.created_at,n.request_id,n.schedule_id"""
        + source
        + ' ORDER BY n.created_at DESC,n.id DESC LIMIT :limit OFFSET :offset',
        limit=limit,
        offset=offset,
        **params,
    )
    total = one(db, 'SELECT count(*) AS n' + source, **params)['n']
    return {'items': items, 'total': total}


@router.post('/notifications/{ident}/read')
@mirror_write('local')
def read_notification(ident: UUID, user=Depends(current_user), db=Depends(get_db, scope='function')):
    mark_notice_read(db, ident, user.id, farm_scope(user))
    return {'read': True}


@router.get('/activity-counts')
def activity_counts(user=Depends(current_user), db=Depends(get_db, scope='function')):
    counts = {'unread_notices': 0, 'pending_changes': 0, 'unread_support': 0, 'pending_support': 0}
    if user.farm_id:
        source, read_at, _status = notice_source()
        counts['unread_notices'] = one(
            db,
            'SELECT count(*) AS n' + source + f' AND {read_at} IS NULL',
            u=user.id,
            f=user.farm_id,
        )['n']
        if can(user, 'changes.track'):
            owner_scope = '' if can(user, 'changes.review') else ' AND r.requested_by=:u'
            counts['pending_changes'] = one(
                db,
                """SELECT count(*) AS n FROM change_requests r
                WHERE r.farm_id=:f AND NOT EXISTS(SELECT 1 FROM change_decisions d WHERE d.request_id=r.id)"""
                + owner_scope,
                f=user.farm_id,
                u=user.id,
            )['n']
    counts['unread_support'] = one(
        db,
        """SELECT count(*) AS n FROM support_requests
        WHERE requester_id=:u AND status<>'pending' AND read_at IS NULL""",
        u=user.id,
    )['n']
    if is_platform_admin(user) and not user.farm_id:
        counts['pending_support'] = one(db, "SELECT count(*) AS n FROM support_requests WHERE status='pending'")['n']
    return counts


def queue_health_reminders(db):
    """Persist one reminder per owner and effective due plan, without fabricating administration."""
    if not db.scalar(text('SELECT pg_try_advisory_xact_lock(804193814)')):
        return
    execute(
        db,
        """INSERT INTO notifications(id,farm_id,recipient_id,schedule_id,channel,status,message,next_attempt_at,created_at)
      SELECT gen_random_uuid(),s.farm_id,a.owner_user_id,s.id,'in_app','pending','Atención sanitaria próxima o vencida: '||s.description,now(),now()
      FROM effective_health_schedules s JOIN farms f ON f.id=s.farm_id JOIN owner_accounts a ON a.id=f.account_id
      WHERE f.active AND a.active AND s.due_at<=now()+interval '24 hours'
      AND NOT EXISTS(SELECT 1 FROM animal_holdings h JOIN animals b ON b.id=h.animal_id WHERE h.id=s.animal_holding_id AND b.status=ANY(:removed))
      AND NOT EXISTS(SELECT 1 FROM notifications n WHERE n.schedule_id=s.id AND n.recipient_id=a.owner_user_id AND n.channel='in_app')""",
        removed=list(change_rules.REMOVED_STATUSES),
    )
